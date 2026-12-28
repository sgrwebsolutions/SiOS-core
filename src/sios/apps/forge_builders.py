"""Offline zero-CDN app builders and optional local-LLM adapter for SiOS App Forge."""

from __future__ import annotations

import html
import json
import re
import urllib.error
import urllib.request
from typing import Any

_BASE_CSS = """
:root {
  --bg: #0f141b;
  --card: #171f2b;
  --border: #2a3648;
  --text: #eef3fa;
  --muted: #93a4bc;
  --accent: #5ba4ff;
  --accent2: #4dd0a5;
  --danger: #f06e6e;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  background: var(--bg);
  color: var(--text);
  min-height: 100vh;
  padding: 24px;
}
.wrap {
  max-width: 760px;
  margin: 0 auto;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 24px;
  box-shadow: 0 12px 36px rgba(0, 0, 0, 0.35);
}
h1 { margin: 0 0 6px; font-size: 1.5rem; }
.sub { margin: 0 0 20px; color: var(--muted); font-size: 0.92rem; }
.row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
input, select, textarea, button {
  font: inherit;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: #101722;
  color: var(--text);
  padding: 10px 12px;
}
button {
  cursor: pointer;
  background: var(--accent);
  color: #08111e;
  border: none;
  font-weight: 600;
}
button.secondary { background: #263244; color: var(--text); }
button.danger { background: var(--danger); color: #fff; }
.card {
  background: #111823;
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px;
  margin-top: 12px;
}
.muted { color: var(--muted); font-size: 0.88rem; }
.badge {
  display: inline-block;
  padding: 3px 9px;
  border-radius: 999px;
  background: #1d2b3e;
  color: var(--accent2);
  font-size: 0.78rem;
  font-weight: 600;
}
""".strip()


def _wrap_html(title: str, subtitle: str, body_html: str, script_js: str) -> str:
    safe_title = html.escape(title, quote=True)
    safe_sub = html.escape(subtitle, quote=True)
    return "\n".join(
        [
            "<!doctype html>",
            '<html lang="en">',
            "<head>",
            '  <meta charset="utf-8">',
            '  <meta name="viewport" content="width=device-width, initial-scale=1">',
            f"  <title>{safe_title}</title>",
            "  <style>",
            _BASE_CSS,
            "  </style>",
            "</head>",
            "<body>",
            '  <main class="wrap">',
            '    <div class="row" style="justify-content:space-between;">',
            f"      <h1>{safe_title}</h1>",
            '      <span class="badge">Offline Local App</span>',
            "    </div>",
            f'    <p class="sub">{safe_sub}</p>',
            body_html,
            "  </main>",
            "  <script>",
            script_js,
            "  </script>",
            "</body>",
            "</html>",
            "",
        ]
    )


def detect_app_archetype(prompt: str) -> str:
    """Classify a plain-language request into a functional offline archetype."""
    low = (prompt or "").lower()
    if any(k in low for k in ("pomodoro", "timer", "countdown", "stopwatch", "focus", "beep", "interval")):
        return "pomodoro"
    if any(k in low for k in ("markdown", "note", "notes", "journal", "diary", "memo", "wiki")):
        return "notes"
    if any(k in low for k in ("convert", "converter", "unit", "currency", "calc", "calculator", "tip", "bill", "split", "celsius", "miles")):
        return "calculator"
    if any(k in low for k in ("habit", "task", "todo", "to-do", "checklist", "tracker", "streak", "chore")):
        return "tracker"
    return "custom"


def _extract_minutes(prompt: str, default: int = 25) -> int:
    m = re.search(r"\b(\d{1,3})\s*(?:min|minute|minutes|m)\b", (prompt or "").lower())
    if m:
        val = int(m.group(1))
        if 1 <= val <= 180:
            return val
    return default


def _build_pomodoro(title: str, prompt: str) -> dict[str, str]:
    mins = _extract_minutes(prompt, 25)
    body = f"""
    <div class="card" style="text-align:center;">
      <div id="mode" class="badge">Focus Session</div>
      <div id="display" style="font-size:4rem;font-weight:700;letter-spacing:2px;margin:18px 0;">{mins:02d}:00</div>
      <div class="row" style="justify-content:center;">
        <button id="startBtn" type="button">Start</button>
        <button id="pauseBtn" class="secondary" type="button">Pause</button>
        <button id="resetBtn" class="secondary" type="button">Reset</button>
      </div>
      <div class="row" style="justify-content:center;margin-top:16px;">
        <button class="secondary preset" data-min="{mins}" data-label="Focus Session" type="button">Focus {mins}m</button>
        <button class="secondary preset" data-min="5" data-label="Short Break" type="button">Break 5m</button>
        <button class="secondary preset" data-min="15" data-label="Long Break" type="button">Long 15m</button>
      </div>
      <p class="muted" style="margin-top:16px;">Completed sessions: <strong id="doneCount">0</strong></p>
    </div>
    """
    js = f"""
    (function() {{
      const KEY = "sios_pomo_done";
      let totalSec = {mins} * 60;
      let leftSec = totalSec;
      let timer = null;
      let done = Number(localStorage.getItem(KEY) || "0");
      const display = document.getElementById("display");
      const modeEl = document.getElementById("mode");
      const doneEl = document.getElementById("doneCount");
      doneEl.textContent = String(done);

      function render() {{
        const m = Math.floor(leftSec / 60);
        const s = leftSec % 60;
        display.textContent = String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
      }}

      function chime() {{
        try {{
          const Ctx = window.AudioContext || window.webkitAudioContext;
          if (!Ctx) return;
          const ctx = new Ctx();
          const osc = ctx.createOscillator();
          const gain = ctx.createGain();
          osc.type = "sine";
          osc.frequency.value = 660;
          gain.gain.value = 0.08;
          osc.connect(gain);
          gain.connect(ctx.destination);
          osc.start();
          setTimeout(() => {{ osc.stop(); ctx.close(); }}, 240);
        }} catch (e) {{}}
      }}

      function stop() {{
        if (timer !== null) {{
          clearInterval(timer);
          timer = null;
        }}
      }}

      document.getElementById("startBtn").addEventListener("click", () => {{
        if (timer !== null) return;
        timer = setInterval(() => {{
          if (leftSec > 0) {{
            leftSec -= 1;
            render();
          }} else {{
            stop();
            done += 1;
            localStorage.setItem(KEY, String(done));
            doneEl.textContent = String(done);
            chime();
          }}
        }}, 1000);
      }});
      document.getElementById("pauseBtn").addEventListener("click", stop);
      document.getElementById("resetBtn").addEventListener("click", () => {{
        stop();
        leftSec = totalSec;
        render();
      }});
      document.querySelectorAll(".preset").forEach((btn) => {{
        btn.addEventListener("click", () => {{
          stop();
          totalSec = Number(btn.dataset.min || "25") * 60;
          leftSec = totalSec;
          modeEl.textContent = btn.dataset.label || "Focus Session";
          render();
        }});
      }});
      render();
    }})();
    """
    return {"index.html": _wrap_html(title, prompt or "Local offline focus timer", body, js)}


def _build_notes(title: str, prompt: str) -> dict[str, str]:
    body = """
    <div class="row">
      <input id="searchBox" type="text" placeholder="Search notes..." style="flex:1;">
      <button id="newBtn" type="button">New Note</button>
    </div>
    <div class="card">
      <input id="noteTitle" type="text" placeholder="Note title" style="width:100%;margin-bottom:8px;">
      <textarea id="noteBody" rows="6" placeholder="Write markdown (# Heading, **bold**, - list)..." style="width:100%;"></textarea>
      <div class="row" style="margin-top:8px;">
        <button id="saveBtn" type="button">Save Note</button>
        <button id="delBtn" class="danger" type="button">Delete</button>
      </div>
    </div>
    <div class="card">
      <div class="muted" style="margin-bottom:6px;">Live Preview</div>
      <div id="preview"></div>
    </div>
    <div id="noteList"></div>
    """
    js = r"""
    (function() {
      const KEY = "sios_notes_v1";
      let notes = JSON.parse(localStorage.getItem(KEY) || "[]");
      let activeId = notes.length ? notes[0].id : null;
      const searchBox = document.getElementById("searchBox");
      const titleEl = document.getElementById("noteTitle");
      const bodyEl = document.getElementById("noteBody");
      const previewEl = document.getElementById("preview");
      const listEl = document.getElementById("noteList");

      function esc(s) {
        return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      }

      function renderMarkdown(md) {
        return esc(md)
          .replace(/^### (.+)$/gm, "<h4>$1</h4>")
          .replace(/^## (.+)$/gm, "<h3>$1</h3>")
          .replace(/^# (.+)$/gm, "<h2>$1</h2>")
          .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
          .replace(/^- (.+)$/gm, "<li>$1</li>")
          .replace(/\n/g, "<br>");
      }

      function persist() {
        localStorage.setItem(KEY, JSON.stringify(notes));
      }

      function renderList() {
        const q = (searchBox.value || "").trim().toLowerCase();
        listEl.innerHTML = "";
        notes
          .filter((n) => !q || n.title.toLowerCase().includes(q) || n.body.toLowerCase().includes(q))
          .forEach((n) => {
            const div = document.createElement("div");
            div.className = "card";
            div.style.cursor = "pointer";
            div.innerHTML = "<strong>" + esc(n.title || "Untitled") + "</strong><div class='muted'>" + esc(n.body.slice(0, 80)) + "</div>";
            div.addEventListener("click", () => {
              activeId = n.id;
              titleEl.value = n.title;
              bodyEl.value = n.body;
              previewEl.innerHTML = renderMarkdown(n.body);
            });
            listEl.appendChild(div);
          });
      }

      bodyEl.addEventListener("input", () => {
        previewEl.innerHTML = renderMarkdown(bodyEl.value);
      });
      searchBox.addEventListener("input", renderList);
      document.getElementById("newBtn").addEventListener("click", () => {
        activeId = null;
        titleEl.value = "";
        bodyEl.value = "";
        previewEl.innerHTML = "";
      });
      document.getElementById("saveBtn").addEventListener("click", () => {
        const t = titleEl.value.trim() || "Untitled";
        const b = bodyEl.value;
        if (activeId) {
          const item = notes.find((n) => n.id === activeId);
          if (item) { item.title = t; item.body = b; }
        } else {
          activeId = "n_" + Date.now();
          notes.unshift({ id: activeId, title: t, body: b });
        }
        persist();
        renderList();
      });
      document.getElementById("delBtn").addEventListener("click", () => {
        if (!activeId) return;
        notes = notes.filter((n) => n.id !== activeId);
        activeId = null;
        titleEl.value = "";
        bodyEl.value = "";
        previewEl.innerHTML = "";
        persist();
        renderList();
      });
      renderList();
    })();
    """
    return {"index.html": _wrap_html(title, prompt or "Offline markdown notes with local search", body, js)}


def _build_tip_calculator(title: str, prompt: str) -> dict[str, str]:
    body = """
    <div class="card">
      <div class="row" style="gap:10px;flex-wrap:wrap;">
        <label class="muted" for="billInput">Bill ($):</label>
        <input id="billInput" type="number" step="0.01" min="0" value="48.00" style="width:120px;">
        <label class="muted" for="tipPct">Tip (%):</label>
        <input id="tipPct" type="number" step="1" min="0" max="100" value="18" style="width:80px;">
        <label class="muted" for="splitCount">People:</label>
        <input id="splitCount" type="number" step="1" min="1" max="50" value="2" style="width:70px;">
      </div>
      <div class="row" style="margin-top:12px;gap:8px;">
        <button type="button" class="secondary tipPreset" data-pct="10">10%</button>
        <button type="button" class="secondary tipPreset" data-pct="15">15%</button>
        <button type="button" class="secondary tipPreset" data-pct="18">18%</button>
        <button type="button" class="secondary tipPreset" data-pct="20">20%</button>
        <button type="button" class="secondary tipPreset" data-pct="25">25%</button>
      </div>
      <div style="margin-top:16px;font-size:1.45rem;font-weight:700;" id="tipSummary">Tip: $8.64 | Total: $56.64</div>
      <div class="muted" style="margin-top:6px;font-size:1rem;" id="perPerson">Per person: $28.32</div>
    </div>
    """
    js = r"""
    (function() {
      const billEl = document.getElementById("billInput");
      const tipEl = document.getElementById("tipPct");
      const splitEl = document.getElementById("splitCount");
      const sumEl = document.getElementById("tipSummary");
      const ppEl = document.getElementById("perPerson");

      function compute() {
        const bill = Math.max(0, Number(billEl.value) || 0);
        const pct = Math.max(0, Math.min(200, Number(tipEl.value) || 0));
        const people = Math.max(1, Math.round(Number(splitEl.value) || 1));
        const tip = bill * (pct / 100);
        const total = bill + tip;
        const each = total / people;
        sumEl.textContent = "Tip: $" + tip.toFixed(2) + " | Total: $" + total.toFixed(2);
        ppEl.textContent = people > 1 ? ("Per person (" + people + "): $" + each.toFixed(2)) : ("Total for 1 person: $" + total.toFixed(2));
      }

      document.querySelectorAll(".tipPreset").forEach(function(btn) {
        btn.addEventListener("click", function() {
          tipEl.value = btn.getAttribute("data-pct") || "18";
          compute();
        });
      });
      billEl.addEventListener("input", compute);
      tipEl.addEventListener("input", compute);
      splitEl.addEventListener("input", compute);
      compute();
    })();
    """
    return {"index.html": _wrap_html(title, prompt or "Offline tip and bill-split calculator", body, js)}


def _build_calculator(title: str, prompt: str) -> dict[str, str]:
    if any(k in (prompt or "").lower() for k in ("tip", "bill split", "gratuity")):
        return _build_tip_calculator(title, prompt)
    body = """
    <div class="card">
      <div class="row">
        <input id="valInput" type="number" step="any" value="100" style="width:140px;">
        <select id="convType">
          <option value="km_mi">Kilometers to Miles</option>
          <option value="mi_km">Miles to Kilometers</option>
          <option value="c_f">Celsius to Fahrenheit</option>
          <option value="f_c">Fahrenheit to Celsius</option>
          <option value="kg_lb">Kilograms to Pounds</option>
          <option value="lb_kg">Pounds to Kilograms</option>
          <option value="eur_usd">EUR to USD (offline rate)</option>
          <option value="usd_eur">USD to EUR (offline rate)</option>
        </select>
        <button id="calcBtn" type="button">Convert</button>
      </div>
      <div style="margin-top:14px;font-size:1.6rem;font-weight:700;" id="resultOut">62.1371 mi</div>
      <div class="row" style="margin-top:12px;">
        <label class="muted" for="fxRate">Offline EUR/USD rate:</label>
        <input id="fxRate" type="number" step="0.001" value="1.08" style="width:110px;">
      </div>
    </div>
    """
    js = r"""
    (function() {
      const valEl = document.getElementById("valInput");
      const typeEl = document.getElementById("convType");
      const rateEl = document.getElementById("fxRate");
      const outEl = document.getElementById("resultOut");

      function compute() {
        const v = Number(valEl.value);
        const r = Math.max(0.0001, Number(rateEl.value) || 1.08);
        if (!Number.isFinite(v)) {
          outEl.textContent = "Enter a valid number";
          return;
        }
        const t = typeEl.value;
        let res = 0;
        let unit = "";
        if (t === "km_mi") { res = v * 0.621371; unit = "mi"; }
        else if (t === "mi_km") { res = v / 0.621371; unit = "km"; }
        else if (t === "c_f") { res = (v * 9) / 5 + 32; unit = "F"; }
        else if (t === "f_c") { res = ((v - 32) * 5) / 9; unit = "C"; }
        else if (t === "kg_lb") { res = v * 2.20462; unit = "lb"; }
        else if (t === "lb_kg") { res = v / 2.20462; unit = "kg"; }
        else if (t === "eur_usd") { res = v * r; unit = "USD"; }
        else if (t === "usd_eur") { res = v / r; unit = "EUR"; }
        outEl.textContent = res.toFixed(4).replace(/\.?0+$/, "") + " " + unit;
      }

      document.getElementById("calcBtn").addEventListener("click", compute);
      valEl.addEventListener("input", compute);
      typeEl.addEventListener("change", compute);
      rateEl.addEventListener("input", compute);
      compute();
    })();
    """
    return {"index.html": _wrap_html(title, prompt or "Offline unit and currency converter", body, js)}


def _build_tracker(title: str, prompt: str) -> dict[str, str]:
    body = """
    <div class="row">
      <input id="itemInput" type="text" placeholder="Add a habit or task..." style="flex:1;">
      <button id="addBtn" type="button">Add</button>
    </div>
    <div class="card">
      <div class="muted" id="summary">0 of 0 completed</div>
    </div>
    <div id="items"></div>
    """
    js = """
    (function() {
      const KEY = "sios_tracker_v1";
      let items = JSON.parse(localStorage.getItem(KEY) || "[]");
      const inp = document.getElementById("itemInput");
      const listEl = document.getElementById("items");
      const sumEl = document.getElementById("summary");

      function persist() { localStorage.setItem(KEY, JSON.stringify(items)); }
      function render() {
        listEl.innerHTML = "";
        let done = 0;
        items.forEach((it, idx) => {
          if (it.done) done += 1;
          const row = document.createElement("div");
          row.className = "card row";
          row.style.justifyContent = "space-between";
          const left = document.createElement("label");
          left.style.display = "flex";
          left.style.gap = "10px";
          left.style.alignItems = "center";
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.checked = Boolean(it.done);
          cb.addEventListener("change", () => {
            it.done = cb.checked;
            if (it.done) it.streak = (it.streak || 0) + 1;
            persist();
            render();
          });
          const span = document.createElement("span");
          span.textContent = it.text + " (streak: " + (it.streak || 0) + ")";
          if (it.done) span.style.textDecoration = "line-through";
          left.appendChild(cb);
          left.appendChild(span);
          const del = document.createElement("button");
          del.className = "secondary";
          del.type = "button";
          del.textContent = "Remove";
          del.addEventListener("click", () => {
            items.splice(idx, 1);
            persist();
            render();
          });
          row.appendChild(left);
          row.appendChild(del);
          listEl.appendChild(row);
        });
        sumEl.textContent = done + " of " + items.length + " completed";
      }

      document.getElementById("addBtn").addEventListener("click", () => {
        const text = inp.value.trim();
        if (!text) return;
        items.push({ text, done: false, streak: 0 });
        inp.value = "";
        persist();
        render();
      });
      render();
    })();
    """
    return {"index.html": _wrap_html(title, prompt or "Offline habit and task tracker", body, js)}


def _build_custom_web(title: str, prompt: str) -> dict[str, str]:
    body = """
    <div class="card">
      <div class="row">
        <input id="entryText" type="text" placeholder="Add an entry..." style="flex:1;">
        <button id="addEntryBtn" type="button">Save Entry</button>
      </div>
      <div id="entries" style="margin-top:12px;"></div>
    </div>
    """
    js = """
    (function() {
      const KEY = "sios_custom_entries_v1";
      let entries = JSON.parse(localStorage.getItem(KEY) || "[]");
      const inp = document.getElementById("entryText");
      const out = document.getElementById("entries");
      function render() {
        out.innerHTML = "";
        entries.forEach((txt, i) => {
          const d = document.createElement("div");
          d.className = "card row";
          d.style.justifyContent = "space-between";
          const s = document.createElement("span");
          s.textContent = txt;
          const b = document.createElement("button");
          b.type = "button";
          b.className = "secondary";
          b.textContent = "Delete";
          b.addEventListener("click", () => {
            entries.splice(i, 1);
            localStorage.setItem(KEY, JSON.stringify(entries));
            render();
          });
          d.appendChild(s);
          d.appendChild(b);
          out.appendChild(d);
        });
      }
      document.getElementById("addEntryBtn").addEventListener("click", () => {
        const v = inp.value.trim();
        if (!v) return;
        entries.unshift(v);
        inp.value = "";
        localStorage.setItem(KEY, JSON.stringify(entries));
        render();
      });
      render();
    })();
    """
    return {"index.html": _wrap_html(title, prompt or "Custom local mini-app", body, js)}


def _build_python_cli(title: str, prompt: str) -> dict[str, str]:
    safe_title = json.dumps(title)
    safe_prompt = json.dumps(prompt or title)
    code = f'''"""Self-contained offline SiOS Python CLI mini-app."""

from __future__ import annotations

import argparse
import json
import math
import sys

APP_TITLE = {safe_title}
APP_DESCRIPTION = {safe_prompt}


def convert_value(value: float, mode: str) -> tuple[float, str]:
    if mode == "km_mi":
        return value * 0.621371, "mi"
    if mode == "mi_km":
        return value / 0.621371, "km"
    if mode == "c_f":
        return (value * 9.0) / 5.0 + 32.0, "F"
    if mode == "f_c":
        return ((value - 32.0) * 5.0) / 9.0, "C"
    return value, "units"


def run_smoke_test() -> dict[str, object]:
    val, unit = convert_value(100.0, "km_mi")
    ok = math.isclose(val, 62.1371, rel_tol=1e-4) and unit == "mi"
    return {{"ok": ok, "title": APP_TITLE, "sample": f"{{val:.4f}} {{unit}}"}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{{APP_TITLE}} — {{APP_DESCRIPTION}}")
    parser.add_argument("--smoke-test", action="store_true", help="Run offline self-check")
    parser.add_argument("--value", type=float, default=1.0, help="Numeric input")
    parser.add_argument("--mode", choices=["km_mi", "mi_km", "c_f", "f_c", "raw"], default="km_mi")
    args = parser.parse_args(argv)
    if args.smoke_test:
        res = run_smoke_test()
        print(json.dumps(res))
        return 0 if res["ok"] else 1
    out, unit = convert_value(args.value, args.mode)
    print(f"{{out:.4f}} {{unit}}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
    return {"main.py": code}


def try_generate_with_local_llm(prompt: str, title: str, kind: str) -> dict[str, str] | None:
    """Optionally ask local Ollama (via BrainManager active model) for an offline app.

    Returns None immediately if Ollama is unavailable or output is unusable.
    """
    model = "qwen2.5:1.5b"
    try:
        from sios.brain.manager import BrainManager

        status = BrainManager().status()
        active = status.get("active_model") if isinstance(status, dict) else None
        if isinstance(active, str) and active.strip():
            model = active.strip()
    except (ImportError, OSError, RuntimeError, ValueError):
        pass

    target_file = "index.html" if kind == "web" else "main.py"
    sys_msg = (
        f"Generate a single self-contained offline {target_file} for the app '{title}'. "
        "No external URLs, no CDN scripts, no fetch/XMLHttpRequest/WebSocket, no network imports. "
        "Output ONLY the raw file content."
    )
    payload = json.dumps(
        {
            "model": model,
            "prompt": f"{sys_msg}\n\nUser request: {prompt}",
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return None
    text = str(data.get("response") or "").strip()
    if not text:
        return None
    # Strip optional markdown code fences
    fence = re.search(r"```(?:html|python|py)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    if kind == "web" and "<html" not in text.lower():
        return None
    if kind == "python" and "def " not in text:
        return None
    return {target_file: text + "\n"}


def build_offline_app_files(
    prompt: str,
    *,
    title: str,
    kind: str = "web",
    use_llm: bool = False,
) -> tuple[dict[str, str], str]:
    """Generate offline app files. Returns (files_map, generator_source)."""
    if use_llm:
        llm_files = try_generate_with_local_llm(prompt, title, kind)
        if llm_files:
            return llm_files, "local_llm"

    if kind == "python":
        return _build_python_cli(title, prompt), "offline_builder:python_cli"

    archetype = detect_app_archetype(prompt)
    builders: dict[str, Any] = {
        "pomodoro": _build_pomodoro,
        "notes": _build_notes,
        "calculator": _build_calculator,
        "tracker": _build_tracker,
        "custom": _build_custom_web,
    }
    builder = builders.get(archetype, _build_custom_web)
    return builder(title, prompt), f"offline_builder:{archetype}"
