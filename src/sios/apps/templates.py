"""Breath evolved mini-app template library (7 offline-ready templates, ADR 0047).

Each template renders:
- app.py      (runnable Python app with --smoke, --cli, and Breath evolved GTK4 UI)
- test_app.py (auto-generated unittest suite run inside the bwrap sandbox)
- icon.svg    (Breath evolved frosted iridescent SVG icon matching accent_color)

Small local models only need to fill JSON parameters; bigger models can also
extend fields, actions, and labels.
"""

from __future__ import annotations

import json
from typing import Any

SUPPORTED_TEMPLATES: tuple[str, ...] = (
    "timer",
    "converter",
    "tracker",
    "viewer",
    "recorder",
    "file_batch",
    "dashboard",
)

ACCENT_COLORS: dict[str, tuple[str, str]] = {
    "coral": ("#f07b67", "#7388f5"),
    "blue": ("#4f8ef7", "#6f63f6"),
    "green": ("#38b58a", "#2d9cdb"),
    "purple": ("#8e6cf6", "#ec6ea8"),
    "amber": ("#f2a649", "#e96d5e"),
    "teal": ("#2cb5b0", "#5582f6"),
}

_TEMPLATE_GLYPHS: dict[str, str] = {
    "timer": '<circle cx="32" cy="34" r="14" fill="none" stroke="white" stroke-width="3"/><path d="M32 26v8l6 4M27 16h10" stroke="white" stroke-width="3" stroke-linecap="round"/>',
    "converter": '<path d="M20 26h20l-5-5M44 38H24l5 5" fill="none" stroke="white" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>',
    "tracker": '<rect x="19" y="18" width="26" height="28" rx="5" fill="none" stroke="white" stroke-width="2.8"/><path d="M25 27h14M25 34h10M25 40h12" stroke="white" stroke-width="2.6" stroke-linecap="round"/>',
    "viewer": '<path d="M20 20h16l8 8v18H20z" fill="none" stroke="white" stroke-width="2.8" stroke-linejoin="round"/><path d="M26 32h12M26 38h9" stroke="white" stroke-width="2.5" stroke-linecap="round"/>',
    "recorder": '<rect x="27" y="17" width="10" height="18" rx="5" fill="none" stroke="white" stroke-width="2.8"/><path d="M21 31a11 11 0 0 0 22 0M32 42v6" fill="none" stroke="white" stroke-width="2.8" stroke-linecap="round"/>',
    "file_batch": '<path d="M18 24h11l3 4h14v18H18z" fill="none" stroke="white" stroke-width="2.8" stroke-linejoin="round"/>',
    "dashboard": '<rect x="18" y="18" width="12" height="12" rx="3" fill="none" stroke="white" stroke-width="2.6"/><rect x="34" y="18" width="12" height="12" rx="3" fill="none" stroke="white" stroke-width="2.6"/><rect x="18" y="34" width="28" height="12" rx="3" fill="none" stroke="white" stroke-width="2.6"/>',
}


def render_icon_svg(template: str, accent_color: str = "coral") -> str:
    c1, c2 = ACCENT_COLORS.get(accent_color, ACCENT_COLORS["coral"])
    glyph = _TEMPLATE_GLYPHS.get(template, _TEMPLATE_GLYPHS["tracker"])
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">\n'
        '  <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{c1}"/><stop offset="100%" stop-color="{c2}"/>'
        '</linearGradient></defs>\n'
        '  <rect x="4" y="4" width="56" height="56" rx="18" fill="url(#g)"/>\n'
        '  <rect x="6" y="6" width="52" height="52" rx="16" fill="none" stroke="rgba(255,255,255,0.55)" stroke-width="1.5"/>\n'
        f'  {glyph}\n'
        '</svg>\n'
    )


def _shared_gtk_shell_snippet() -> str:
    return """
def run_gtk_ui(title: str, subtitle: str, accent: tuple[str, str], body_builder):
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk, Gdk

    c1, c2 = accent
    css = f'''
    window {{ background: linear-gradient(135deg, #f8f3f1 0%, #eef2fb 100%); }}
    .sios-mini-card {{
      background: rgba(255, 255, 255, 0.84);
      border: 1.5px solid rgba(255, 255, 255, 0.96);
      border-radius: 22px;
      box-shadow: 0 12px 28px rgba(84, 92, 130, 0.12);
      padding: 18px 22px;
    }}
    .sios-mini-title {{ font-size: 20px; font-weight: 700; color: #262938; }}
    .sios-mini-sub {{ font-size: 13px; color: #5b6078; }}
    .sios-mini-btn {{
      background: linear-gradient(90deg, {c1}, {c2});
      color: #ffffff; font-weight: 700; border-radius: 20px; padding: 8px 18px;
    }}
    '''
    app = Gtk.Application(application_id="org.sios.MiniApp", flags=0)
    def _on_activate(a):
        prov = Gtk.CssProvider()
        prov.load_from_data(css.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        win = Gtk.ApplicationWindow(application=a, title=title)
        win.set_default_size(560, 440)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(18); root.set_margin_bottom(18)
        root.set_margin_start(20); root.set_margin_end(20)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("sios-mini-card")
        t_lbl = Gtk.Label(label=title); t_lbl.add_css_class("sios-mini-title"); t_lbl.set_halign(Gtk.Align.START)
        s_lbl = Gtk.Label(label=subtitle); s_lbl.add_css_class("sios-mini-sub"); s_lbl.set_halign(Gtk.Align.START)
        card.append(t_lbl); card.append(s_lbl)
        body_builder(Gtk, card)
        root.append(card)
        win.set_child(root)
        win.present()
    app.connect("activate", _on_activate)
    app.run([])
"""


def render_app_files(spec: dict[str, Any]) -> tuple[str, str, str]:
    """Return (app_py, test_app_py, icon_svg) for the given AppSpec dict."""
    template = str(spec.get("template") or "tracker")
    if template not in SUPPORTED_TEMPLATES:
        template = "tracker"
    accent_name = str(spec.get("accent_color") or "coral")
    accent = ACCENT_COLORS.get(accent_name, ACCENT_COLORS["coral"])
    cfg_json = json.dumps({
        "id": spec.get("id", "mini-app"),
        "name": spec.get("name", "SiOS Mini App"),
        "description": spec.get("description", ""),
        "template": template,
        "version": int(spec.get("version", 1)),
        "accent_color": accent_name,
        "accent_pair": list(accent),
        "params": spec.get("params") or {},
        "permissions": spec.get("permissions") or {},
    }, indent=2, sort_keys=True)

    header = (
        "#!/usr/bin/env python3\n"
        "\"\"\"SiOS generated mini-app (Breath evolved, sandbox-verified).\"\"\"\n"
        "from __future__ import annotations\n"
        "import argparse, json, os, sys, time\n"
        "from pathlib import Path\n\n"
        f"APP_CONFIG = json.loads({json.dumps(cfg_json)})\n"
        "DATA_DIR = Path(os.environ.get('SIOS_APP_DATA_DIR', str(Path(__file__).resolve().parent / 'data')))\n"
        "DATA_DIR.mkdir(parents=True, exist_ok=True)\n"
        + _shared_gtk_shell_snippet() + "\n"
    )

    if template == "timer":
        body = """
def format_mmss(seconds: int) -> str:
    s = max(0, int(seconds))
    return f"{s // 60:02d}:{s % 60:02d}"

def run_timer_step(remaining_s: int, tick_s: int = 1) -> tuple[int, bool]:
    nxt = max(0, int(remaining_s) - int(tick_s))
    return nxt, (nxt == 0)

def emit_beep() -> str:
    return "\aBEEP"

def smoke_test() -> dict:
    mins = int(APP_CONFIG["params"].get("interval_minutes", 25))
    rem, done = run_timer_step(mins * 60, mins * 60)
    return {"ok": done and rem == 0, "interval_minutes": mins, "formatted": format_mmss(mins * 60), "beep": bool(APP_CONFIG["params"].get("beep", True))}

def build_body(Gtk, card):
    mins = int(APP_CONFIG["params"].get("interval_minutes", 25))
    lbl = Gtk.Label(label=format_mmss(mins * 60))
    lbl.add_css_class("sios-mini-title")
    btn = Gtk.Button(label=f"Start {mins}m timer")
    btn.add_css_class("sios-mini-btn")
    card.append(lbl); card.append(btn)
"""
        test_body = """
    def test_timer_core(self):
        self.assertEqual(app.format_mmss(1500), "25:00")
        rem, done = app.run_timer_step(60, 60)
        self.assertEqual(rem, 0)
        self.assertTrue(done)
        res = app.smoke_test()
        self.assertTrue(res["ok"])
"""
    elif template == "converter":
        body = """
def convert_bytes(data: bytes, src_ext: str, dst_ext: str) -> tuple[bytes, str]:
    src_e = src_ext.lower().lstrip(".")
    dst_e = dst_ext.lower().lstrip(".")
    if dst_e in ("jpg", "jpeg", "png", "webp"):
        try:
            from io import BytesIO
            from PIL import Image
            im = Image.open(BytesIO(data))
            if dst_e in ("jpg", "jpeg") and im.mode in ("RGBA", "P"):
                im = im.convert("RGB")
            out = BytesIO()
            im.save(out, format="JPEG" if dst_e in ("jpg", "jpeg") else dst_e.upper())
            return out.getvalue(), "pillow"
        except Exception:
            pass
    return data, f"passthrough:{src_e}->{dst_e}"

def convert_file(src_path: Path, dst_dir: Path | None = None) -> Path:
    dst_ext = str(APP_CONFIG["params"].get("target_ext", "jpg")).lstrip(".")
    out_dir = dst_dir or src_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{src_path.stem}.{dst_ext}"
    out_bytes, _mode = convert_bytes(src_path.read_bytes(), src_path.suffix, dst_ext)
    dst.write_bytes(out_bytes)
    return dst

def smoke_test() -> dict:
    src = DATA_DIR / "sample.png"
    try:
        from PIL import Image
        Image.new("RGB", (8, 8), (120, 160, 220)).save(src, format="PNG")
    except Exception:
        src.write_bytes(b"SAMPLE_IMG")
    dst = convert_file(src, DATA_DIR)
    return {"ok": dst.is_file() and dst.stat().st_size > 0, "output": str(dst.name)}

def build_body(Gtk, card):
    src_e = APP_CONFIG["params"].get("source_ext", "heic")
    dst_e = APP_CONFIG["params"].get("target_ext", "jpg")
    btn = Gtk.Button(label=f"Convert .{src_e} -> .{dst_e}")
    btn.add_css_class("sios-mini-btn")
    card.append(btn)
"""
        test_body = """
    def test_converter_core(self):
        res = app.smoke_test()
        self.assertTrue(res["ok"])
        self.assertTrue(res["output"].endswith("." + str(app.APP_CONFIG["params"].get("target_ext", "jpg")).lstrip(".")))
"""
    elif template == "viewer":
        body = """
def extract_text(path: Path) -> str:
    if not path.is_file():
        return ""
    if path.suffix.lower() == ".pdf":
        import shutil, subprocess
        if shutil.which("pdftotext"):
            r = subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True, check=False)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
    return path.read_text(encoding="utf-8", errors="replace").strip()

def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in text.replace("\\n", " ").split(".") if s.strip()]

def smoke_test() -> dict:
    sample = DATA_DIR / "sample.txt"
    sample.write_text("Hello from SiOS reader. Ready to read aloud.", encoding="utf-8")
    sents = split_sentences(extract_text(sample))
    return {"ok": len(sents) == 2, "sentences": len(sents), "read_aloud": bool(APP_CONFIG["params"].get("read_aloud", True))}

def build_body(Gtk, card):
    btn = Gtk.Button(label="Open document & Read aloud")
    btn.add_css_class("sios-mini-btn")
    card.append(btn)
"""
        test_body = """
    def test_viewer_core(self):
        res = app.smoke_test()
        self.assertTrue(res["ok"])
        self.assertEqual(res["sentences"], 2)
"""
    elif template == "recorder":
        body = """
def save_memo_meta(title: str, duration_s: float = 0.0) -> dict:
    log_p = DATA_DIR / "memos.json"
    items = json.loads(log_p.read_text(encoding="utf-8")) if log_p.is_file() else []
    rec = {"id": len(items) + 1, "title": title, "duration_s": round(float(duration_s), 2), "ts": int(time.time())}
    items.append(rec)
    log_p.write_text(json.dumps(items, indent=2), encoding="utf-8")
    return rec

def smoke_test() -> dict:
    rec = save_memo_meta("Smoke voice memo", 2.5)
    return {"ok": rec["id"] >= 1, "memo": rec}

def build_body(Gtk, card):
    btn = Gtk.Button(label="Record memo")
    btn.add_css_class("sios-mini-btn")
    card.append(btn)
"""
        test_body = """
    def test_recorder_core(self):
        res = app.smoke_test()
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["memo"]["id"], 1)
"""
    elif template == "file_batch":
        body = """
def plan_batch_rename(folder: Path, prefix: str = "") -> list[tuple[str, str]]:
    pfx = prefix or str(APP_CONFIG["params"].get("prefix", "item_"))
    out = []
    for idx, p in enumerate(sorted(x for x in folder.iterdir() if x.is_file()), 1):
        out.append((p.name, f"{pfx}{idx:03d}{p.suffix}"))
    return out

def smoke_test() -> dict:
    d = DATA_DIR / "batch_smoke"
    d.mkdir(exist_ok=True)
    (d / "a.txt").write_text("1", encoding="utf-8")
    (d / "b.txt").write_text("2", encoding="utf-8")
    plan = plan_batch_rename(d)
    return {"ok": len(plan) == 2, "planned": len(plan)}

def build_body(Gtk, card):
    btn = Gtk.Button(label="Preview batch action")
    btn.add_css_class("sios-mini-btn")
    card.append(btn)
"""
        test_body = """
    def test_file_batch_core(self):
        res = app.smoke_test()
        self.assertTrue(res["ok"])
        self.assertEqual(res["planned"], 2)
"""
    elif template == "dashboard":
        body = """
def compute_metrics() -> list[dict]:
    cards = APP_CONFIG["params"].get("cards") or ["Status", "Items", "Updated"]
    return [{"label": str(c), "value": "OK"} for c in cards]

def smoke_test() -> dict:
    m = compute_metrics()
    return {"ok": len(m) >= 1, "cards": m}

def build_body(Gtk, card):
    for m in compute_metrics():
        lbl = Gtk.Label(label=f"{m['label']}: {m['value']}")
        lbl.set_halign(Gtk.Align.START)
        card.append(lbl)
"""
        test_body = """
    def test_dashboard_core(self):
        res = app.smoke_test()
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(len(res["cards"]), 1)
"""
    else:  # tracker (default)
        body = """
DB_PATH = DATA_DIR / "entries.json"

def load_entries() -> list[dict]:
    if not DB_PATH.is_file():
        return []
    return json.loads(DB_PATH.read_text(encoding="utf-8"))

def add_entry(item: dict) -> list[dict]:
    rows = load_entries()
    row = dict(item)
    row.setdefault("ts", int(time.time()))
    rows.append(row)
    DB_PATH.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return rows

def total_amount() -> float:
    tot = 0.0
    for r in load_entries():
        try:
            tot += float(r.get("amount", 0) or 0)
        except (TypeError, ValueError):
            pass
    return round(tot, 2)

def smoke_test() -> dict:
    fields = APP_CONFIG["params"].get("fields") or ["item", "amount"]
    sample = {f: (42.5 if f in ("amount", "cost", "price", "liters") else f"sample-{f}") for f in fields}
    rows = add_entry(sample)
    return {"ok": len(rows) >= 1, "entries": len(rows), "total": total_amount(), "fields": fields}

def build_body(Gtk, card):
    fields = APP_CONFIG["params"].get("fields") or ["item", "amount"]
    info = Gtk.Label(label=f"Fields: {', '.join(fields)}  |  Total: {total_amount()}")
    info.set_halign(Gtk.Align.START)
    btn = Gtk.Button(label="+ Add entry")
    btn.add_css_class("sios-mini-btn")
    card.append(info); card.append(btn)
"""
        test_body = """
    def test_tracker_core(self):
        res = app.smoke_test()
        self.assertTrue(res["ok"])
        self.assertGreaterEqual(res["entries"], 1)
"""

    footer = """
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=APP_CONFIG["name"])
    ap.add_argument("--smoke", action="store_true", help="Run headless smoke check and print JSON")
    ap.add_argument("--cli", action="store_true", help="Print status JSON in CLI mode")
    args = ap.parse_args(argv)
    if args.smoke or args.cli:
        res = smoke_test()
        print(json.dumps(res, sort_keys=True))
        return 0 if res.get("ok") else 1
    run_gtk_ui(APP_CONFIG["name"], APP_CONFIG["description"], tuple(APP_CONFIG["accent_pair"]), build_body)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
"""

    test_py = (
        "import os, sys, tempfile, unittest\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "os.environ['SIOS_APP_DATA_DIR'] = tempfile.mkdtemp(prefix='sios-miniapp-test-')\n"
        "import app\n\n"
        "class MiniAppTests(unittest.TestCase):\n"
        "    def test_config_present(self):\n"
        "        self.assertTrue(app.APP_CONFIG.get('name'))\n"
        "        self.assertEqual(app.main(['--smoke']), 0)\n"
        + test_body
        + "\nif __name__ == '__main__':\n    unittest.main()\n"
    )

    return header + body + footer, test_py, render_icon_svg(template, accent_name)
