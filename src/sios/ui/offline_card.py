"""Breath evolved frosted-glass card for Weeks Offline, Then Catch Up (ADR 0050)."""

from __future__ import annotations

from pathlib import Path

from sios.offline.config import load_offline_settings, prepare_offline_plan, save_offline_settings
from sios.offline.queue import OfflineGoalQueue


def build_offline_card(gtk_mod, *, base_dir: Path | None = None, on_close=None):
    """Return a GTK4 frosted-glass card for offline readiness, metered budget, and catch-up."""
    Gtk = gtk_mod
    st = load_offline_settings(base_dir)
    q = OfflineGoalQueue(base_dir)
    plan = prepare_offline_plan(42, settings=st)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    root.add_css_class("glass-card")
    root.set_margin_top(24)
    root.set_margin_bottom(24)
    root.set_margin_start(28)
    root.set_margin_end(28)

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    title = Gtk.Label(label="Offline Readiness & Smart Catch-Up")
    title.set_xalign(0.0)
    title.set_hexpand(True)
    title.add_css_class("title-2")
    hdr.append(title)
    if on_close is not None:
        btn_x = Gtk.Button(label="Close")
        btn_x.connect("clicked", lambda *_: on_close())
        hdr.append(btn_x)
    root.append(hdr)

    info = Gtk.Label(label=f"{plan.summary}\nQueued offline tasks: {len(q.pending())}  •  Weekly data budget left: {st.remaining_budget_mb():.0f} / {st.weekly_budget_mb:.0f} MB  •  Ship LAN cache sharing: {'ON' if st.lan_cache_sharing else 'OFF'}")
    info.set_wrap(True)
    info.set_xalign(0.0)
    root.append(info)

    row_m = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    lm = Gtk.Label(label="Pause automatic catch-up on metered / satellite connections")
    lm.set_xalign(0.0)
    lm.set_hexpand(True)
    sw_m = Gtk.Switch()
    sw_m.set_active(st.pause_on_metered)
    def _on_m(sw, _pspec):
        cur = load_offline_settings(base_dir)
        cur.pause_on_metered = bool(sw.get_active())
        save_offline_settings(cur, base_dir)
    sw_m.connect("notify::active", _on_m)
    row_m.append(lm)
    row_m.append(sw_m)
    root.append(row_m)

    return root
