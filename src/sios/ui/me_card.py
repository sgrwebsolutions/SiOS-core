"""Breath evolved GTK4 glass bar suggestions & 'What do you know about me?' view (ADR 0052)."""

from __future__ import annotations

from pathlib import Path

from sios.personal.engine import PersonalLearningEngine


def build_me_card(gtk_mod, *, base_dir: Path | None = None, current_day: int = 7, hour: int = 9, on_close=None):
    """Return a Breath evolved frosted-glass card with personalized suggestions & privacy controls."""
    Gtk = gtk_mod
    eng = PersonalLearningEngine(base_dir)
    info = eng.what_do_you_know()
    sugs = eng.get_suggestions(current_day=current_day, hour=hour)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    root.add_css_class("glass-card")
    root.set_margin_top(24)
    root.set_margin_bottom(24)
    root.set_margin_start(28)
    root.set_margin_end(28)

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    title = Gtk.Label(label="What do you want to do today? — Personal Suggestions")
    title.set_xalign(0.0)
    title.set_hexpand(True)
    title.add_css_class("title-2")
    hdr.append(title)
    if on_close is not None:
        bx = Gtk.Button(label="Close")
        bx.connect("clicked", lambda *_: on_close())
        hdr.append(bx)
    root.append(hdr)

    sub = Gtk.Label(label=f"100% local-only model (never leaves your PC)  •  Language: {info['preferred_language'].upper()}  •  Routines learned: {len(info['routines'])}  •  Paused: {'YES' if info['paused'] else 'NO'}")
    sub.set_wrap(True)
    sub.set_xalign(0.0)
    sub.add_css_class("dim-label")
    root.append(sub)

    # Personalized one-tap suggestion chips with transparent "because you usually..." + "Don't learn this"
    for s in sugs:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        col.set_hexpand(True)
        lt = Gtk.Label(label=s.title)
        lt.set_xalign(0.0)
        lw = Gtk.Label(label=s.why)
        lw.set_xalign(0.0)
        lw.add_css_class("dim-label")
        col.append(lt)
        col.append(lw)
        row.append(col)
        if s.kind != "gentle_intro":
            b_no = Gtk.Button(label="Don't learn this")
            b_no.connect("clicked", lambda _b, k=s.key: eng.dont_learn(k))
            row.append(b_no)
        root.append(row)

    ctrl_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    b_reset = Gtk.Button(label="Full reset")
    b_reset.connect("clicked", lambda *_: eng.reset())
    ctrl_row.append(b_reset)
    root.append(ctrl_row)
    return root
