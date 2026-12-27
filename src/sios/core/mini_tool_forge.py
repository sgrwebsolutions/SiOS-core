"""Offline Mini-Tool Maker — ask for an everyday mini-app and get one in < 1s (ADR 0111).

Generates self-contained, single-file offline HTML mini-apps saved in
SIOS_HOME/mini_tools/<tool_id>.html (0o600) with metadata in index.json (0o600).

Security invariants:
- Strict Content-Security-Policy meta tag (default-src 'none'; style-src 'unsafe-inline';
  script-src 'unsafe-inline') — zero network, zero fetch, zero external CDNs.
- 100% DOM-safe rendering (document.createElement + textContent, ZERO innerHTML).
- User-supplied prompt/title/items are safely JSON-escaped for <script> embedding so
  XSS payloads in prompts are rendered inertly as plain text.
- Deletion requires a two-step single-use confirm_token.
"""

from __future__ import annotations

import html
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_TOOL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TOKEN_TTL_SECONDS = 1800
_MAX_PENDING_DELETES = 64

_CSP_CONTENT = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"

_TEMPLATE_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "pomodoro",
        "Pomodoro Timer",
        ("pomodoro", "focus timer", "study timer", "25 min", "work timer", "timer"),
    ),
    (
        "unit_converter",
        "Unit Converter",
        ("unit converter", "converter", "convert", "km to miles", "celsius", "fahrenheit", "weight"),
    ),
    (
        "expense_splitter",
        "Expense Splitter",
        ("expense splitter", "split bill", "bill splitter", "split expense", "tip calculator", "splitter"),
    ),
    (
        "packing_checklist",
        "Packing Checklist",
        ("packing checklist", "packing list", "checklist", "todo", "to-do", "trip list"),
    ),
    (
        "breathing_timer",
        "Focus Breathing Timer",
        ("breathing", "breathe", "box breathing", "calm timer", "relax timer", "meditation"),
    ),
)

_SHARED_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body {
  margin: 0; padding: 18px; font-family: system-ui, -apple-system, sans-serif;
  background: radial-gradient(circle at top, #18223d 0%, #0b1020 75%);
  color: #edf2ff; min-height: 100vh;
}
.card {
  max-width: 520px; margin: 0 auto; padding: 18px; border-radius: 16px;
  background: rgba(255,255,255,0.06); border: 1px solid rgba(255,255,255,0.12);
  box-shadow: 0 12px 32px rgba(0,0,0,0.35);
}
h1 { margin: 0 0 6px; font-size: 1.2rem; font-weight: 600; }
.sub { margin: 0 0 14px; font-size: 0.85rem; color: #a8b6d9; }
.row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin: 10px 0; }
input, select, button {
  font: inherit; border-radius: 10px; border: 1px solid rgba(255,255,255,0.16);
  background: rgba(15,23,42,0.75); color: #edf2ff; padding: 8px 12px;
}
input, select { flex: 1 1 140px; min-width: 0; }
button {
  cursor: pointer; background: rgba(99,179,237,0.22); border-color: rgba(99,179,237,0.45);
  font-weight: 600;
}
button:hover { background: rgba(99,179,237,0.34); }
.big { font-size: 2.4rem; font-weight: 700; letter-spacing: 0.04em; text-align: center; margin: 14px 0; }
.pill {
  display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 0.8rem;
  background: rgba(129,230,217,0.16); color: #9ae6d4;
}
ul { list-style: none; padding: 0; margin: 10px 0 0; display: grid; gap: 6px; }
li {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 8px 10px; border-radius: 10px; background: rgba(255,255,255,0.05);
}
.done { text-decoration: line-through; opacity: 0.6; }
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_base_dir(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env)
    return Path.home() / ".sios"


def _tools_dir(base_dir: Path) -> Path:
    d = base_dir / "mini_tools"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(str(d), 0o700)
    return d


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))
    os.chmod(str(path), 0o600)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _safe_json_for_script(obj: Any) -> str:
    """Serialize obj to JSON that is safe inside an HTML <script> block."""
    raw = json.dumps(obj, ensure_ascii=True)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def detect_mini_tool_template(request_text: str) -> tuple[str, str]:
    """Return (template_key, default_label) for a plain-English mini-tool request."""
    low = str(request_text or "").strip().lower()
    # Check breathing before generic timer so "focus breathing timer" picks breathing_timer
    for key in ("breathing_timer", "expense_splitter", "packing_checklist", "unit_converter", "pomodoro"):
        for spec_key, label, keywords in _TEMPLATE_SPECS:
            if spec_key != key:
                continue
            if any(kw in low for kw in keywords):
                return spec_key, label
    return "pomodoro", "Pomodoro Timer"


def _template_script(template_key: str) -> str:
    if template_key == "pomodoro":
        return """
const root = document.getElementById("app");
const phaseEl = mk("span", "pill", "Focus (25:00)");
const display = mk("div", "big", "25:00");
const row = mk("div", "row");
const startBtn = mk("button", "", "Start");
const pauseBtn = mk("button", "", "Pause");
const resetBtn = mk("button", "", "Reset");
const modeBtn = mk("button", "", "Switch Break (5m)");
row.append(startBtn, pauseBtn, resetBtn, modeBtn);
root.append(phaseEl, display, row);
let isBreak = false, seconds = 25 * 60, handle = null;
function render() {
  const m = String(Math.floor(seconds / 60)).padStart(2, "0");
  const s = String(seconds % 60).padStart(2, "0");
  display.textContent = m + ":" + s;
  phaseEl.textContent = isBreak ? "Short Break" : "Focus Session";
}
startBtn.onclick = () => {
  if (handle) return;
  handle = setInterval(() => {
    if (seconds > 0) { seconds -= 1; render(); }
    else { clearInterval(handle); handle = null; phaseEl.textContent = "Session Complete"; }
  }, 1000);
};
pauseBtn.onclick = () => { if (handle) { clearInterval(handle); handle = null; } };
resetBtn.onclick = () => { if (handle) { clearInterval(handle); handle = null; } seconds = isBreak ? 300 : 1500; render(); };
modeBtn.onclick = () => { if (handle) { clearInterval(handle); handle = null; } isBreak = !isBreak; seconds = isBreak ? 300 : 1500; modeBtn.textContent = isBreak ? "Switch Focus (25m)" : "Switch Break (5m)"; render(); };
render();
"""
    if template_key == "unit_converter":
        return """
const root = document.getElementById("app");
const valInput = mk("input"); valInput.type = "number"; valInput.value = "10";
const sel = mk("select");
const modes = [
  ["km_mi", "Kilometers -> Miles", v => (v * 0.621371).toFixed(2) + " mi"],
  ["mi_km", "Miles -> Kilometers", v => (v * 1.60934).toFixed(2) + " km"],
  ["c_f", "Celsius -> Fahrenheit", v => (v * 9 / 5 + 32).toFixed(1) + " F"],
  ["f_c", "Fahrenheit -> Celsius", v => ((v - 32) * 5 / 9).toFixed(1) + " C"],
  ["kg_lb", "Kilograms -> Pounds", v => (v * 2.20462).toFixed(2) + " lb"],
  ["lb_kg", "Pounds -> Kilograms", v => (v / 2.20462).toFixed(2) + " kg"]
];
modes.forEach(([k, label]) => { const o = mk("option", "", label); o.value = k; sel.appendChild(o); });
const out = mk("div", "big", "");
const row = mk("div", "row"); row.append(valInput, sel);
root.append(row, out);
function update() {
  const n = parseFloat(valInput.value);
  const found = modes.find(m => m[0] === sel.value) || modes[0];
  out.textContent = Number.isFinite(n) ? found[2](n) : "--";
}
valInput.oninput = update; sel.onchange = update; update();
"""
    if template_key == "expense_splitter":
        return """
const root = document.getElementById("app");
const totalIn = mk("input"); totalIn.type = "number"; totalIn.value = "60"; totalIn.placeholder = "Total amount";
const peopleIn = mk("input"); peopleIn.type = "number"; peopleIn.min = "1"; peopleIn.value = "3"; peopleIn.placeholder = "People";
const tipIn = mk("input"); tipIn.type = "number"; tipIn.min = "0"; tipIn.value = "10"; tipIn.placeholder = "Tip %";
const row = mk("div", "row"); row.append(totalIn, peopleIn, tipIn);
const out = mk("div", "big", "");
const detail = mk("div", "sub", "");
root.append(row, out, detail);
function calc() {
  const total = Math.max(0, parseFloat(totalIn.value) || 0);
  const people = Math.max(1, parseInt(peopleIn.value, 10) || 1);
  const tipPct = Math.max(0, parseFloat(tipIn.value) || 0);
  const grand = total * (1 + tipPct / 100);
  const each = grand / people;
  out.textContent = each.toFixed(2) + " each";
  detail.textContent = "Total with " + tipPct + "% tip: " + grand.toFixed(2) + " split across " + people;
}
totalIn.oninput = calc; peopleIn.oninput = calc; tipIn.oninput = calc; calc();
"""
    if template_key == "packing_checklist":
        return """
const root = document.getElementById("app");
const inp = mk("input"); inp.type = "text"; inp.placeholder = "Add an item...";
const addBtn = mk("button", "", "Add");
const row = mk("div", "row"); row.append(inp, addBtn);
const list = mk("ul");
const countEl = mk("span", "pill", "");
root.append(countEl, row, list);
const items = [
  { text: "Passport / ID", done: false },
  { text: "Phone charger", done: false },
  { text: "Water bottle", done: false },
  { text: "Headphones", done: false }
];
function render() {
  list.textContent = "";
  const doneCount = items.filter(i => i.done).length;
  countEl.textContent = doneCount + " / " + items.length + " packed";
  items.forEach((it, idx) => {
    const li = mk("li");
    const label = mk("span", it.done ? "done" : "", it.text);
    const btn = mk("button", "", it.done ? "Undo" : "Done");
    btn.onclick = () => { items[idx].done = !items[idx].done; render(); };
    li.append(label, btn);
    list.appendChild(li);
  });
}
addBtn.onclick = () => {
  const v = inp.value.trim();
  if (!v) return;
  items.push({ text: v, done: false });
  inp.value = "";
  render();
};
render();
"""
    return """
const root = document.getElementById("app");
const phases = [["Inhale", 4], ["Hold", 4], ["Exhale", 4], ["Hold", 4]];
const pill = mk("span", "pill", "Box Breathing (4-4-4-4)");
const big = mk("div", "big", "Ready");
const row = mk("div", "row");
const startBtn = mk("button", "", "Start");
const stopBtn = mk("button", "", "Stop");
row.append(startBtn, stopBtn);
root.append(pill, big, row);
let idx = 0, left = 4, handle = null;
function show() {
  big.textContent = phases[idx][0] + " (" + left + "s)";
}
startBtn.onclick = () => {
  if (handle) return;
  show();
  handle = setInterval(() => {
    left -= 1;
    if (left <= 0) { idx = (idx + 1) % phases.length; left = phases[idx][1]; }
    show();
  }, 1000);
};
stopBtn.onclick = () => { if (handle) { clearInterval(handle); handle = null; } idx = 0; left = 4; big.textContent = "Ready"; };
"""


def _render_mini_tool_html(title: str, request_text: str, template_key: str) -> str:
    safe_title_tag = html.escape(title, quote=True)
    meta_json = _safe_json_for_script(
        {
            "title": title,
            "request": request_text,
            "template": template_key,
        }
    )
    body_script = _template_script(template_key)
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        f'  <meta http-equiv="Content-Security-Policy" content="{_CSP_CONTENT}">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{safe_title_tag}</title>\n"
        f"  <style>{_SHARED_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '  <main class="card">\n'
        '    <h1 id="tool-title"></h1>\n'
        '    <p class="sub" id="tool-sub"></p>\n'
        '    <div id="app"></div>\n'
        "  </main>\n"
        "  <script>\n"
        "    (function () {\n"
        '      "use strict";\n'
        f"      const META = {meta_json};\n"
        "      function mk(tag, cls, text) {\n"
        "        const el = document.createElement(tag);\n"
        "        if (cls) el.className = cls;\n"
        "        if (text !== undefined) el.textContent = String(text);\n"
        "        return el;\n"
        "      }\n"
        '      document.getElementById("tool-title").textContent = META.title;\n'
        '      document.getElementById("tool-sub").textContent = "Offline SiOS Mini-Tool • " + META.request;\n'
        f"{body_script}\n"
        "    })();\n"
        "  </script>\n"
        "</body>\n"
        "</html>\n"
    )


def create_mini_tool(
    request_text: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Generate and persist a sandboxed single-file offline HTML mini-tool."""
    req = str(request_text or "").strip()
    if not req:
        return {"ok": False, "error": "Describe the mini-tool you want (e.g. 'make me a pomodoro timer')."}

    base = _resolve_base_dir(base_dir)
    tdir = _tools_dir(base)
    template_key, default_label = detect_mini_tool_template(req)
    title = req[:80] if len(req) <= 80 else req[:77] + "..."
    tool_id = f"{template_key}_{secrets.token_hex(4)}"

    rendered = _render_mini_tool_html(title, req, template_key)
    html_path = tdir / f"{tool_id}.html"
    _atomic_write_text(html_path, rendered)

    index_path = tdir / "index.json"
    raw = _load_json(index_path, [])
    entries: list[dict[str, Any]] = raw if isinstance(raw, list) else []
    meta = {
        "tool_id": tool_id,
        "title": title,
        "request": req,
        "template": template_key,
        "template_label": default_label,
        "created_at": _utc_now(),
        "size_bytes": len(rendered.encode("utf-8")),
    }
    entries.insert(0, meta)
    _atomic_write_text(index_path, json.dumps(entries, indent=2, sort_keys=True))

    return {
        "ok": True,
        "tool": meta,
        "html": rendered,
        "template": template_key,
        "message": f"Created offline {default_label} ('{tool_id}').",
    }


def list_mini_tools(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    """List saved offline mini-tools (newest first)."""
    base = _resolve_base_dir(base_dir)
    tdir = base / "mini_tools"
    index_path = tdir / "index.json"
    raw = _load_json(index_path, [])
    entries: list[dict[str, Any]] = [
        item
        for item in (raw if isinstance(raw, list) else [])
        if isinstance(item, dict)
        and _TOOL_ID_RE.match(str(item.get("tool_id") or ""))
        and (tdir / f"{item['tool_id']}.html").is_file()
    ]
    return {"ok": True, "count": len(entries), "tools": entries}


def get_mini_tool_html(
    tool_id: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return the saved single-file HTML for one mini-tool."""
    tid = str(tool_id or "").strip()
    if not _TOOL_ID_RE.match(tid):
        return {"ok": False, "error": "Invalid mini-tool id."}
    base = _resolve_base_dir(base_dir)
    tdir = base / "mini_tools"
    html_path = tdir / f"{tid}.html"
    if not html_path.is_file() or html_path.is_symlink():
        return {"ok": False, "error": f"Mini-tool '{tid}' not found."}
    listed = list_mini_tools(base_dir=base)
    meta = next((t for t in listed["tools"] if t.get("tool_id") == tid), {"tool_id": tid})
    return {
        "ok": True,
        "tool_id": tid,
        "tool": meta,
        "html": html_path.read_text(encoding="utf-8"),
    }


def request_delete_mini_tool(
    tool_id: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Step 1 of two-step deletion: issue a single-use confirm_token bound to tool_id."""
    tid = str(tool_id or "").strip()
    if not _TOOL_ID_RE.match(tid):
        return {"ok": False, "error": "Invalid mini-tool id."}
    base = _resolve_base_dir(base_dir)
    tdir = _tools_dir(base)
    if not (tdir / f"{tid}.html").is_file():
        return {"ok": False, "error": f"Mini-tool '{tid}' not found."}

    pending_path = tdir / "pending_deletes.json"
    now = time.time()
    raw = _load_json(pending_path, {})
    pending: dict[str, Any] = raw if isinstance(raw, dict) else {}
    pruned = {
        tok: meta
        for tok, meta in pending.items()
        if isinstance(meta, dict) and (now - float(meta.get("ts", 0))) < _TOKEN_TTL_SECONDS
    }
    if len(pruned) >= _MAX_PENDING_DELETES:
        oldest = sorted(pruned.items(), key=lambda kv: float(kv[1].get("ts", 0)))
        for tok, _ in oldest[: len(pruned) - _MAX_PENDING_DELETES + 1]:
            pruned.pop(tok, None)

    token = f"mt_del_{secrets.token_urlsafe(16)}"
    pruned[token] = {"tool_id": tid, "ts": now, "created_at": _utc_now()}
    _atomic_write_text(pending_path, json.dumps(pruned, indent=2, sort_keys=True))

    return {
        "ok": True,
        "needs_confirm": True,
        "tool_id": tid,
        "confirm_token": token,
        "message": f"Confirm deletion of mini-tool '{tid}' using this single-use token.",
    }


def delete_mini_tool(
    tool_id: str,
    confirm_token: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Step 2 of two-step deletion: validate & consume single-use confirm_token and remove tool."""
    tid = str(tool_id or "").strip()
    token = str(confirm_token or "").strip()
    if not _TOOL_ID_RE.match(tid):
        return {"ok": False, "error": "Invalid mini-tool id."}
    if not token:
        return {"ok": False, "error": "A single-use confirm_token is required to delete a mini-tool."}

    base = _resolve_base_dir(base_dir)
    tdir = _tools_dir(base)
    pending_path = tdir / "pending_deletes.json"
    raw = _load_json(pending_path, {})
    pending: dict[str, Any] = raw if isinstance(raw, dict) else {}

    meta = pending.pop(token, None)
    _atomic_write_text(pending_path, json.dumps(pending, indent=2, sort_keys=True))

    if not isinstance(meta, dict) or meta.get("tool_id") != tid:
        return {"ok": False, "error": "Invalid, mismatched, or already-used delete confirm_token."}
    if (time.time() - float(meta.get("ts", 0))) >= _TOKEN_TTL_SECONDS:
        return {"ok": False, "error": "Delete confirm_token has expired. Request deletion again."}

    html_path = tdir / f"{tid}.html"
    if html_path.is_file() and not html_path.is_symlink():
        html_path.unlink()

    index_path = tdir / "index.json"
    idx_raw = _load_json(index_path, [])
    remaining = [
        item for item in (idx_raw if isinstance(idx_raw, list) else [])
        if isinstance(item, dict) and item.get("tool_id") != tid
    ]
    _atomic_write_text(index_path, json.dumps(remaining, indent=2, sort_keys=True))

    return {
        "ok": True,
        "deleted": True,
        "tool_id": tid,
        "message": f"Deleted mini-tool '{tid}'.",
    }
