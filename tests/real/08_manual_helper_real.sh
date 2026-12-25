#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 8: Manual Mode + Helper on the REAL GTK4 SiOS shell.
# Real SiOS UI (python3 -m sios ui --demo-screen manual) under Xvfb
#   -> xdotool drives real pointer/keyboard input
#   -> real AT-SPI tree (gi Atspi) + X11 window title read by SiOS ScreenObserver
#   -> scenario A: repeated failed clicks on an unresponsive spot -> "Do you want some help?"
#   -> scenario B: help search "how do i make text bigger" -> offer -> Yes -> "... is this what you wanted to do?"
#      -> Yes, do it -> real QuickSettingsBackend display scale change (visible in the shell) -> `sios undo`
#   -> false positive: ordinary clicks on folder buttons never trigger an offer.
# CI skip-if-missing: exits 0 with SKIP if Xvfb, xdotool, GTK4 or AT-SPI bindings are absent.

cd "$(dirname "$0")/../.."
if ! command -v Xvfb >/dev/null 2>&1 || ! command -v xdotool >/dev/null 2>&1 || ! command -v import >/dev/null 2>&1; then
  echo "SKIP: Xvfb, xdotool or ImageMagick not installed"
  exit 0
fi
if ! python3 -c "import gi; gi.require_version('Gtk', '4.0'); from gi.repository import Gtk" 2>/dev/null; then
  echo "SKIP: GTK4 Python bindings not installed"
  exit 0
fi
if ! python3 -c "import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi" 2>/dev/null; then
  echo "SKIP: AT-SPI introspection bindings (gir1.2-atspi-2.0) not installed"
  exit 0
fi

export PYTHONPATH="${PYTHONPATH:-src}"
DISP="${SIOS_REAL_DISPLAY:-:11}"
OWN_XVFB=""
if ! xdotool getdisplaygeometry --display "$DISP" >/dev/null 2>&1 && ! DISPLAY="$DISP" xdotool getdisplaygeometry >/dev/null 2>&1; then
  DISP=":96"
  Xvfb "$DISP" -screen 0 1600x1000x24 -ac >/dev/null 2>&1 &
  OWN_XVFB=$!
  sleep 1
fi
pkill -f "python3 -m sios ui --demo-screen manual" 2>/dev/null || true
WORK="$(mktemp -d -t sios-real-helper-XXXXXX)"
UI_PID=""
cleanup() {
  [ -n "$UI_PID" ] && kill "$UI_PID" 2>/dev/null || true
  pkill -f "sios ui --demo-screen manual --windowed" 2>/dev/null || true
  [ -n "$OWN_XVFB" ] && kill "$OWN_XVFB" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

DISPLAY="$DISP" GSK_RENDERER=cairo GDK_BACKEND=x11 LIBGL_ALWAYS_SOFTWARE=1 SIOS_HOME="$WORK/home" \
  python3 -m sios ui --demo-screen manual --windowed >"$WORK/ui.log" 2>&1 &
UI_PID=$!

DISPLAY="$DISP" SIOS_HOME="$WORK/home" SIOS_REAL_WORK="$WORK" python3 - <<'PY'
import json, os, subprocess, sys, time
from pathlib import Path

import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi
from PIL import Image

Atspi.init()
work = Path(os.environ["SIOS_REAL_WORK"])
home = Path(os.environ["SIOS_HOME"])

from sios.helper.screen import ScreenObserver, read_atspi_labels


def sh(*args):
    return subprocess.run(list(args), capture_output=True, text=True)


def sios_window():
    r = sh("xdotool", "search", "--name", "^SiOS$")
    ids = [w for w in r.stdout.split() if w.strip()]
    return ids[-1] if ids else ""


wid = ""
deadline = time.time() + 25
while time.time() < deadline:
    wid = sios_window()
    if wid:
        break
    time.sleep(0.3)
assert wid, "SiOS window did not appear"


SNAPSHOT = r'''
import json, gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi
Atspi.init()
out = []
def walk(n):
    for j in range(n.get_child_count()):
        c = n.get_child_at_index(j)
        if c is None:
            continue
        try:
            e = c.get_extents(Atspi.CoordType.WINDOW)
            foc = False
            try:
                foc = c.get_state_set().contains(Atspi.StateType.FOCUSED)
            except Exception:
                pass
            out.append({"role": c.get_role_name(), "name": c.get_name() or "", "x": e.x, "y": e.y, "w": e.width, "h": e.height, "focused": foc})
        except Exception:
            pass
        walk(c)
d = Atspi.get_desktop(0)
for i in range(d.get_child_count()):
    a = d.get_child_at_index(i)
    if a is None:
        continue
    for j in range(a.get_child_count()):
        f = a.get_child_at_index(j)
        if f is not None and (f.get_name() or "") == "SiOS":
            walk(a)
print(json.dumps(out))
'''


def nodes():
    # Fresh process each time: libatspi caches the tree inside a long-lived client.
    r = subprocess.run([sys.executable, "-c", SNAPSHOT], capture_output=True, text=True, timeout=20)
    try:
        return json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return []


def labels_now():
    return [n["name"] for n in nodes() if n["role"] in ("button", "label") and n["name"]]


def wait_for(pred, timeout=12.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.25)
    return False


def find_button(name):
    for c in nodes():
        if c["role"] == "button" and c["name"] == name:
            return c
    return None


def frame_extents():
    """Return GTK4 CSD shadow margin (left, top) inside the X11 window.

    AT-SPI CoordType.WINDOW is relative to the content frame (excluding CSD shadow),
    while xdotool --window uses the full X11 window including _GTK_FRAME_EXTENTS.
    """
    r = sh("xprop", "-id", wid, "_GTK_FRAME_EXTENTS")
    if "=" in r.stdout:
        try:
            vals = [int(v.strip()) for v in r.stdout.split("=", 1)[1].split(",")]
            if len(vals) >= 3:
                return vals[0], vals[2]
        except ValueError:
            pass
    return 0, 0


def click_button(name):
    b = find_button(name)
    assert b is not None, f"button {name!r} not found in AT-SPI tree: {labels_now()}"
    dx, dy = frame_extents()
    x, y = b["x"] + dx + int(b["w"] * 0.75), b["y"] + dy + int(b["h"] * 0.75)
    sh("xdotool", "mousemove", "--window", wid, str(x), str(y), "click", "1")
    return (x, y)


def focused_button():
    for c in nodes():
        if c["role"] == "button" and c.get("focused"):
            return c["name"]
    return ""


def activate_button(name):
    """Reach a helper button with Tab and press Return (real keyboard input via xdotool).

    Pointer clicks on the floating helper overlay were not delivered reliably under
    Xvfb, while keyboard activation is; the struggle signals themselves are driven
    by real xdotool pointer clicks and typing.
    """
    assert find_button(name) is not None, f"button {name!r} not found: {labels_now()}"
    for _ in range(30):
        if focused_button() == name:
            sh("xdotool", "key", "Return")
            return
        sh("xdotool", "key", "Tab")
        time.sleep(0.25)
    raise AssertionError(f"could not focus {name!r} with Tab; focused={focused_button()!r}")


def click_at(x, y):
    sh("xdotool", "mousemove", "--window", wid, str(x), str(y), "click", "1")


def text_height():
    """Height in px of the dark text in the manual top bar (real rendered size)."""
    p = work / "shot.png"
    sh("import", "-window", wid, str(p))
    im = Image.open(p).convert("L")
    w, _h = im.size
    ys = [y for y in range(0, 110) for x in range(0, min(w, 1100)) if im.getpixel((x, y)) < 120]
    return (max(ys) - min(ys) + 1) if ys else 0


def scale_cfg():
    try:
        return float(json.loads((home / "config.json").read_text())["quick_settings"]["display_scale"])
    except Exception:
        return 1.0


def offers():
    p = home / "helper_log.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if '"action": "offer"' in l]


assert wait_for(lambda: "Documents" in labels_now(), 25), f"manual mode did not render: {labels_now()}"
time.sleep(1.0)

# 0. Real screen signals: X11 window title + AT-SPI labels through SiOS ScreenObserver
sample = ScreenObserver().sample()
sios_labels = read_atspi_labels()
assert sample is not None and sample.title == "SiOS", sample
assert "Quick Settings" in sios_labels and "Documents" in sios_labels, sios_labels
print("PASS real_screen_signals", json.dumps({
    "window_title": sample.title, "backend": sample.backend,
    "atspi_label_count": len(sios_labels), "atspi_labels": sios_labels[:8],
}))

# 1. False positive: ordinary clicks on real folder buttons must not trigger help
for name in ("Documents", "Photos", "Music"):
    click_button(name)
    time.sleep(0.4)
    click_button("<- Folders") if find_button("<- Folders") else click_button("Files")
    time.sleep(0.4)
click_button("Files")
time.sleep(0.8)
assert not offers(), f"false positive offer on normal folder clicks: {offers()}"
assert "Do you want some help?" not in labels_now()
print("PASS no_false_positive_normal_clicks", json.dumps({"offers": 0}))

# 2. Scenario A: repeated failed clicks on an unresponsive empty spot
geom = sh("xdotool", "getwindowgeometry", "--shell", wid).stdout
g = dict(l.split("=", 1) for l in geom.splitlines() if "=" in l)
H = int(g.get("HEIGHT", "899"))
t0 = time.time()
for i in range(3):
    click_at(120, H - 120)
    time.sleep(0.35)
assert wait_for(lambda: "Do you want some help?" in labels_now()), f"no offer after failed clicks: {labels_now()}"
dt_offer = time.time() - t0
off = offers()[-1]
assert off["event"]["kind"] == "failed_click", off
print("PASS failed_clicks_offer", json.dumps({
    "clicks": 3, "offer_reason": off["reason"], "pill_visible_after_s": round(dt_offer, 2),
    "atspi_pill": [l for l in labels_now() if l in ("Do you want some help?", "Yes", "No thanks")],
}))
click_button("No thanks")
assert wait_for(lambda: "Do you want some help?" not in labels_now())
time.sleep(0.5)

# "No thanks" starts a 5-minute back-off on purpose, so scenario B runs in a fresh SiOS session.

# 3. Scenario B: help search typed with the real keyboard (fresh SiOS session)
for pid in sh("pgrep", "-f", "sios ui --demo-screen manual").stdout.split():
    sh("kill", pid)
time.sleep(1.5)
home = work / "home_b"
os.environ["SIOS_HOME"] = str(home)
env_b = dict(os.environ)
env_b["SIOS_HOME"] = str(home)
ui_b = subprocess.Popen([sys.executable, "-m", "sios", "ui", "--demo-screen", "manual", "--windowed"], env=env_b, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.0)
assert wait_for(lambda: "Documents" in labels_now(), 25), labels_now()
wid = sios_window()
click_button("Files")
time.sleep(1.0)
before_px = text_height()
# focus the search entry: AT-SPI role 'text'
entry = next((c for c in nodes() if c["role"] == "text"), None)
assert entry is not None, "manual search entry not found"
click_at(entry["x"] + entry["w"] // 2, entry["y"] + entry["h"] // 2)
time.sleep(0.3)
sh("xdotool", "type", "--delay", "35", "how do i make text bigger")
sh("xdotool", "key", "Return")
assert wait_for(lambda: "Do you want some help?" in labels_now()), f"no offer after help search: {labels_now()}"
off = offers()[-1]
assert off["event"]["kind"] == "help_query_in_search", off
print("PASS help_search_offer", json.dumps({"query": off["event"]["target"], "offer_reason": off["reason"]}))

click_button("Yes")
assert wait_for(lambda: any("is this what you wanted to do?" in l for l in labels_now())), labels_now()
question = next(l for l in labels_now() if "is this what you wanted to do?" in l)
assert "display scaling" in question.lower(), f"wrong guess for 'make text bigger': {question}"
print("PASS confirm_guess", json.dumps({"question": question}))

before_scale = scale_cfg()
click_button("Yes, do it")
assert wait_for(lambda: scale_cfg() != before_scale, 15), "display scale did not change"
time.sleep(2.0)
after_scale = scale_cfg()
# The helper returns to the chat home; reopen Manual mode and measure the rendered text.
click_button("Manual mode")
assert wait_for(lambda: "Documents" in labels_now(), 10), labels_now()
time.sleep(1.5)
after_px = text_height()
assert after_scale == 1.25, after_scale
assert after_px > before_px, f"shell text did not grow: {before_px}px -> {after_px}px"
print("PASS execute_display_scale", json.dumps({
    "scale_before": before_scale, "scale_after": after_scale,
    "topbar_text_px_before": before_px, "topbar_text_px_after": after_px,
}))

# 4. Undo through the real `sios undo` CLI
r = subprocess.run([sys.executable, "-m", "sios", "undo"], capture_output=True, text=True, env=dict(os.environ))
assert wait_for(lambda: scale_cfg() == before_scale, 5), f"undo failed: {r.stdout} {r.stderr}"
time.sleep(2.5)
undo_px = text_height()
assert undo_px <= before_px + 1, f"shell text did not shrink back: {undo_px}px vs {before_px}px"
print("PASS undo", json.dumps({
    "undo_output": r.stdout.strip(), "scale_after_undo": scale_cfg(), "topbar_text_px_after_undo": undo_px,
}))
print("AREA 8 PASS: real SiOS GTK4 shell + xdotool + AT-SPI helper offer/accept/execute/undo succeeded")
PY
