"""Breath evolved frosted-glass Weekly Privacy Receipt card (ADR 0051)."""

from __future__ import annotations

from pathlib import Path

from sios.privacy.ledger import load_privacy_policy, read_egress_entries, save_privacy_policy
from sios.privacy.receipt import build_weekly_receipt, explain_entry


def build_privacy_card(gtk_mod, *, base_dir: Path | None = None, on_close=None):
    """Return a GTK4 frosted-glass Weekly Privacy Receipt card with kill switch & explain controls."""
    Gtk = gtk_mod
    rec = build_weekly_receipt(base_dir)
    p = rec["payload"]
    pol = load_privacy_policy(base_dir)
    entries = read_egress_entries(base_dir)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    root.add_css_class("glass-card")
    root.set_margin_top(24)
    root.set_margin_bottom(24)
    root.set_margin_start(28)
    root.set_margin_end(28)

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    title = Gtk.Label(label="Weekly Privacy Receipt — Verifiable Proof")
    title.set_xalign(0.0)
    title.set_hexpand(True)
    title.add_css_class("title-2")
    hdr.append(title)
    if on_close is not None:
        bx = Gtk.Button(label="Close")
        bx.connect("clicked", lambda *_: on_close())
        hdr.append(bx)
    root.append(hdr)

    summary = Gtk.Label(label=(
        f"Sent this week: {p['total_bytes_sent']} B ({p['encrypted_pct']}% encrypted)  •  "
        f"Blocked: {p['blocked_count']}  •  Observer alerts: {len(p.get('discrepancies') or [])}\n"
        f"Merkle root: {p['merkle_root'][:24]}…  •  Stayed 100% local: AI chats, files, Rewind, Resume, voice"
    ))
    summary.set_wrap(True)
    summary.set_xalign(0.0)
    root.append(summary)

    # Ants Network Kill Switch right on the receipt
    row_ks = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    lk = Gtk.Label(label="Ants Network Kill Switch (block all P2P/power/sharing traffic)")
    lk.set_xalign(0.0)
    lk.set_hexpand(True)
    sw_ks = Gtk.Switch()
    sw_ks.set_active(pol.ants_kill_switch)
    def _on_ks(sw, _pspec):
        cur = load_privacy_policy(base_dir)
        cur.ants_kill_switch = bool(sw.get_active())
        save_privacy_policy(cur, base_dir)
    sw_ks.connect("notify::active", _on_ks)
    row_ks.append(lk)
    row_ks.append(sw_ks)
    root.append(row_ks)

    explain_lbl = Gtk.Label(label=explain_entry(entries[-1]) if entries else "Nothing left your PC this week.")
    explain_lbl.set_wrap(True)
    explain_lbl.set_xalign(0.0)
    explain_lbl.add_css_class("dim-label")
    root.append(explain_lbl)

    return root
