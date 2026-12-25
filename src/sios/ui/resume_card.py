"""Breath evolved frosted-glass login card for Pick Up Where I Left Off (ADR 0049)."""

from __future__ import annotations

from pathlib import Path

from sios.resume.store import SessionStore


def build_resume_card(gtk_mod, *, base_dir: Path | None = None, on_close=None):
    """Return one gentle GTK4 frosted-glass card at login to restore the user's context."""
    Gtk = gtk_mod
    store = SessionStore(base_dir)
    snap = store.latest()
    st = store.settings()

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    root.add_css_class("glass-card")
    root.set_margin_top(24)
    root.set_margin_bottom(24)
    root.set_margin_start(28)
    root.set_margin_end(28)

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    badge = "Pick Up Where You Left Off — Crash Recovery" if (snap and snap.crash_recovery) else "Pick Up Where You Left Off"
    title = Gtk.Label(label=badge)
    title.set_xalign(0.0)
    title.set_hexpand(True)
    title.add_css_class("title-2")
    hdr.append(title)
    if on_close is not None:
        btn_x = Gtk.Button(label="Dismiss")
        btn_x.connect("clicked", lambda *_: on_close())
        hdr.append(btn_x)
    root.append(hdr)

    summary_text = (
        snap.summary_prompt
        if snap is not None
        else "No previous working session recorded yet. Metadata-only recording is private and can be paused anytime."
    )
    lbl = Gtk.Label(label=summary_text)
    lbl.set_wrap(True)
    lbl.set_xalign(0.0)
    root.append(lbl)

    status_lbl = Gtk.Label(label=f"Recording: {'PAUSED' if st.paused else 'ON'}  •  Metadata-only (no screenshots, no keystrokes, private windows ignored)")
    status_lbl.set_wrap(True)
    status_lbl.set_xalign(0.0)
    status_lbl.add_css_class("dim-label")
    root.append(status_lbl)

    # Subset checkboxes (reopen all or chosen subset)
    checks = {}
    row_sub = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    for key, label in [("documents", "Documents"), ("tabs", "Browser tabs"), ("terminals", "Terminals"), ("goals", "In-progress goals")]:
        cb = Gtk.CheckButton(label=label)
        cb.set_active(True)
        checks[key] = cb
        row_sub.append(cb)
    root.append(row_sub)

    result_lbl = Gtk.Label(label="")
    result_lbl.set_xalign(0.0)
    result_lbl.set_wrap(True)
    root.append(result_lbl)

    actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    btn_reopen = Gtk.Button(label="Reopen selected")
    btn_reopen.add_css_class("suggested-action")
    def _on_reopen(*_):
        if snap is None:
            result_lbl.set_text("Nothing to restore yet.")
            return
        chosen = [k for k, cb in checks.items() if cb.get_active()]
        rep = store.restore_session(snap, subset=chosen, dry_run=True)
        result_lbl.set_text(rep.message)
    btn_reopen.connect("clicked", _on_reopen)
    actions.append(btn_reopen)

    btn_pause = Gtk.Button(label="Resume recording" if st.paused else "Pause recording")
    def _on_pause(*_):
        cur = store.settings()
        cur.paused = not cur.paused
        store.save_settings(cur)
        btn_pause.set_label("Resume recording" if cur.paused else "Pause recording")
        status_lbl.set_text(f"Recording: {'PAUSED' if cur.paused else 'ON'}  •  Metadata-only (no screenshots, no keystrokes, private windows ignored)")
    btn_pause.connect("clicked", _on_pause)
    actions.append(btn_pause)
    root.append(actions)
    return root
