"""Breath evolved frosted-glass Power Sharing card (Borrow / Lend over Ants)."""

from __future__ import annotations

from pathlib import Path

from sios.power.config import CONSENT_COPY_EN, load_power_settings, read_power_privacy_log, save_power_settings
from sios.power.credits import FairShareLedger


def build_power_card(gtk_mod, *, base_dir: Path | None = None, on_close=None):
    """Return a GTK4 frosted-glass card for Borrow Power from the Network."""
    Gtk = gtk_mod
    st = load_power_settings(base_dir)
    led = FairShareLedger(base_dir)
    priv_n = len(read_power_privacy_log(base_dir))

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    root.add_css_class("glass-card")
    root.set_margin_top(24)
    root.set_margin_bottom(24)
    root.set_margin_start(28)
    root.set_margin_end(28)

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    title = Gtk.Label(label="Power Sharing — Ants Network")
    title.set_xalign(0.0)
    title.set_hexpand(True)
    title.add_css_class("title-2")
    hdr.append(title)
    if on_close is not None:
        btn_close = Gtk.Button(label="Close")
        btn_close.connect("clicked", lambda *_: on_close())
        hdr.append(btn_close)
    root.append(hdr)

    consent = Gtk.Label(label=CONSENT_COPY_EN)
    consent.set_wrap(True)
    consent.set_xalign(0.0)
    consent.add_css_class("dim-label")
    root.append(consent)

    status_lbl = Gtk.Label()
    status_lbl.set_xalign(0.0)
    root.append(status_lbl)

    def _refresh() -> None:
        cur = load_power_settings(base_dir)
        lim = cur.limits
        status_lbl.set_text(
            f"Borrow: {'ON' if cur.borrow_enabled else 'OFF'}  •  "
            f"Lend: {'ON' if cur.lend_enabled else 'OFF'}  •  "
            f"Fair-share credits: {led.balance:.1f}  •  Privacy ledger entries: {priv_n}\n"
            f"Limits: idle-only={lim.only_when_idle}, plugged-only={lim.only_when_plugged_in}, "
            f"CPU ≤ {lim.max_cpu_pct}%, GPU ≤ {lim.max_gpu_pct}%, Temp ≤ {lim.max_temp_c}°C, "
            f"Hours {lim.start_hour}:00–{lim.end_hour}:00 (pauses instantly when you use this PC)"
        )

    row_borrow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    lb = Gtk.Label(label="Borrow spare power for heavy tasks & smarter AI brains")
    lb.set_xalign(0.0)
    lb.set_hexpand(True)
    sw_b = Gtk.Switch()
    sw_b.set_active(st.borrow_enabled)
    def _on_borrow(sw, _pspec):
        cur = load_power_settings(base_dir)
        cur.borrow_enabled = bool(sw.get_active())
        save_power_settings(cur, base_dir)
        _refresh()
    sw_b.connect("notify::active", _on_borrow)
    row_borrow.append(lb)
    row_borrow.append(sw_b)
    root.append(row_borrow)

    row_lend = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    ll = Gtk.Label(label="Lend spare power when idle & plugged in (off by default)")
    ll.set_xalign(0.0)
    ll.set_hexpand(True)
    sw_l = Gtk.Switch()
    sw_l.set_active(st.lend_enabled)
    def _on_lend(sw, _pspec):
        cur = load_power_settings(base_dir)
        cur.lend_enabled = bool(sw.get_active())
        save_power_settings(cur, base_dir)
        _refresh()
    sw_l.connect("notify::active", _on_lend)
    row_lend.append(ll)
    row_lend.append(sw_l)
    root.append(row_lend)

    _refresh()
    return root
