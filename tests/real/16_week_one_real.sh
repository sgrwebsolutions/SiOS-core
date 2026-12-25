#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="${ROOT}/src:${PYTHONPATH:-}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "=== 16_week_one_real: 7-day 3-persona Week-One Learning proof + GTK4 glass bar ==="

python3 - "$TMP" << 'PY'
import json, sys
from pathlib import Path
from sios.personal import PersonalLearningEngine

tmp = Path(sys.argv[1])

# --- Persona 1: Student-Field Engineer (16 GB RAM, EN/FR, thesis mornings, RoK evenings, repetitive HEIC task) ---
p1 = PersonalLearningEngine(tmp / "p1_student_field engineer")
accepted_by_day = {}
offered_by_day = {}
for day in range(1, 8):
    p1.observe_event(routine_key="thesis_morning", label="Thesis Morning", hour=9, day=day, apps=["libreoffice", "zotero"], files=["/home/u/thesis/ch1.docx"], lang="fr" if day % 2 else "en", manual_task_key="convert heic to jpg")
    p1.observe_event(routine_key="rok_evening", label="Rise of Kingdoms", hour=20, day=day, apps=["wine"], heavy=True, lang="en")
    sugs = p1.get_suggestions(current_day=day, hour=9, local_ram_gb=16.0)
    offered_by_day[day] = len(sugs)
    acc = 0
    for s in sugs:
        assert "because" in s.why.lower() or s.kind == "gentle_intro"
        if s.kind in ("shortcut_offer", "routine", "app_maker_offer"):
            p1.record_feedback(s.key, accepted=True, day=day)
            acc += 1
    accepted_by_day[day] = acc
p1.bind_shortcut("my thesis stuff", "thesis_morning")
assert p1.resolve_personal_phrase("the usual", hour=9)["routine_key"] == "thesis_morning"
assert p1.resolve_personal_phrase("my thesis stuff", hour=9)["routine_key"] == "thesis_morning"
pw_p1 = p1.plan_prewarm(current_day=7, hour=9, local_ram_gb=16.0)
assert not pw_p1.lean_mode and "libreoffice" in pw_p1.items
d7_p1 = p1.get_suggestions(current_day=7, hour=9, local_ram_gb=16.0)
assert 2 <= len(d7_p1) <= 3, d7_p1
assert any(s.kind == "app_maker_offer" for s in d7_p1)
d3_to_7_offered = sum(offered_by_day[d] for d in range(3, 8))
d3_to_7_accepted = sum(accepted_by_day[d] for d in range(3, 8))
precision = round(d3_to_7_accepted / max(1, d3_to_7_offered), 3)
assert precision >= 0.85, f"precision too low: {precision}"
print(f"[PASS] Persona 1 (Student-Field Engineer): days 3-7 precision={precision} ({d3_to_7_accepted}/{d3_to_7_offered}), day7_sugs={len(d7_p1)}, prewarm={pw_p1.items}")

# --- Persona 2: Gamer (32 GB RAM, destructive guard, refusal suppression, 21-day decay) ---
p2 = PersonalLearningEngine(tmp / "p2_gamer")
assert p2.observe_event(routine_key="bad", label="Wipe disk", goal_prompt="wipe disk now", hour=21, day=1) is False
for day in range(1, 5):
    p2.observe_event(routine_key="steam_night", label="Steam Gaming", hour=21, day=day, apps=["steam", "discord"], heavy=True)
    p2.observe_event(routine_key="old_stream", label="Old Stream", hour=21, day=day, apps=["obs"])
p2.record_feedback("old_stream", accepted=False, day=4)
p2.record_feedback("old_stream", accepted=False, day=5)
assert not any(s.key == "old_stream" for s in p2.get_suggestions(current_day=7, hour=21, local_ram_gb=32.0))
conf_d7 = p2.profile().routines["steam_night"].confidence
p2.apply_decay(current_day=28, half_life_days=7.0)
conf_d28 = p2.profile().routines["steam_night"].confidence
assert conf_d28 < conf_d7 * 0.2, (conf_d7, conf_d28)
print(f"[PASS] Persona 2 (Gamer): destructive=blocked, refusal_suppressed=yes, decay={conf_d7:.2f}->{conf_d28:.2f}")

# --- Persona 3: Grandparent on weak 4 GB PC (strictly lean + forget + full reset) ---
p3 = PersonalLearningEngine(tmp / "p3_grandparent")
for day in range(1, 8):
    p3.observe_event(routine_key="morning_news", label="Morning News & Family Call", hour=10, day=day, apps=["firefox"], lang="fr")
pw_p3 = p3.plan_prewarm(current_day=7, hour=10, local_ram_gb=4.0)
assert pw_p3.lean_mode and pw_p3.items == [], pw_p3
p3.forget("morning_news")
assert "morning_news" not in p3.profile().routines
p3.observe_event(routine_key="temp", label="Temp", hour=10, day=8)
p3.reset()
assert len(p3.profile().routines) == 0
print("[PASS] Persona 3 (Grandparent 4 GB PC): lean_mode=True, prewarm=[], forget+reset=OK")
PY

# --- GTK4 Glass Bar Suggestions Card under Xvfb (:16) ---
Xvfb :16 -screen 0 1280x800x24 >/dev/null 2>&1 &
XVFB_PID=$!
trap 'kill "$XVFB_PID" 2>/dev/null || true; rm -rf "$TMP"' EXIT
sleep 0.6
DISPLAY=:16 GSK_RENDERER=cairo SIOS_HOME="$TMP/ui_home" python3 - "$TMP" << 'PY'
import sys
from pathlib import Path
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib
from sios.personal import PersonalLearningEngine
from sios.ui.me_card import build_me_card

tmp = Path(sys.argv[1])
eng = PersonalLearningEngine(tmp / "ui_personal")
for d in range(1, 8):
    eng.observe_event(routine_key="thesis_morning", label="Thesis Morning", hour=9, day=d, apps=["libreoffice", "zotero"], manual_task_key="convert heic")
app = Gtk.Application(application_id="org.sios.weekone.proof")
rendered = {"ok": False}
def on_activate(a):
    w = Gtk.ApplicationWindow(application=a)
    w.set_default_size(900, 560)
    w.set_child(build_me_card(Gtk, base_dir=tmp / "ui_personal", current_day=7, hour=9))
    w.present()
    def done():
        rendered["ok"] = w.get_visible()
        a.quit()
        return False
    GLib.timeout_add(350, done)
app.connect("activate", on_activate)
app.run([])
assert rendered["ok"], "GTK4 me_card did not render"
print("[PASS] GTK4 Breath evolved glass bar suggestions card rendered under Xvfb")
PY
echo "=== 16_week_one_real: ALL CHECKS PASSED ==="
