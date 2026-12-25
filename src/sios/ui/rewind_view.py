"""Breath evolved scrubbable Rewind Timeline view (GTK4)."""

from __future__ import annotations

from typing import Any, Callable

from sios.rewind.engine import RewindEngine, RewindPreview
from sios.rewind.timeline import TimelineEvent, build_timeline


REWIND_CSS = """
.sios-rewind-header {
  background: rgba(255, 255, 255, 0.72);
  border: 1.5px solid rgba(255, 255, 255, 0.94);
  border-radius: 26px;
  box-shadow: 0 12px 28px rgba(84, 92, 130, 0.11);
  padding: 12px 22px;
}

.sios-rewind-title {
  font-size: 20px;
  font-weight: 700;
  color: #262938;
}

.sios-rewind-subtitle {
  font-size: 13px;
  color: #5b6078;
}

.sios-rewind-scrubber-card {
  background: linear-gradient(135deg, rgba(255, 255, 255, 0.80), rgba(236, 244, 255, 0.76));
  border: 1.5px solid rgba(255, 255, 255, 0.96);
  border-radius: 24px;
  box-shadow: 0 14px 32px rgba(84, 92, 130, 0.12);
  padding: 16px 22px;
}

.sios-rewind-event-row {
  background: rgba(255, 255, 255, 0.70);
  border: 1px solid rgba(255, 255, 255, 0.92);
  border-radius: 16px;
  padding: 10px 16px;
}

.sios-rewind-event-selected {
  background: rgba(226, 238, 255, 0.90);
  border: 1.5px solid rgba(108, 146, 248, 0.78);
  border-radius: 16px;
  padding: 10px 16px;
}

.sios-rewind-preview-card {
  background: rgba(255, 255, 255, 0.86);
  border: 1.5px solid rgba(255, 255, 255, 0.98);
  border-radius: 22px;
  box-shadow: 0 14px 32px rgba(84, 92, 130, 0.13);
  padding: 16px 22px;
}

.sios-rewind-time-badge {
  font-size: 12px;
  font-weight: 700;
  color: #4f67d6;
}
"""


def build_rewind_screen(
    Gtk: Any,
    *,
    on_back: Callable[[], None],
    engine: RewindEngine | None = None,
) -> tuple[Any, Callable[[], None]]:
    """Build the Breath evolved scrubbable Rewind timeline screen.

    Returns (root_widget, refresh_fn).
    """
    eng = engine or RewindEngine()
    state: dict[str, Any] = {
        "scope": "whole_system",
        "keep_newer": True,
        "events": [],
        "snaps": [],
        "selected_idx": 0,
        "preview": None,
    }

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
    root.set_margin_top(18)
    root.set_margin_bottom(20)
    root.set_margin_start(28)
    root.set_margin_end(28)

    # Top frosted glass header
    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
    hdr.add_css_class("sios-rewind-header")

    back_btn = Gtk.Button(label="<- Back")
    back_btn.add_css_class("sios-pill-btn")
    back_btn.connect("clicked", lambda _b: on_back())
    hdr.append(back_btn)

    title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    title_lbl = Gtk.Label(label="Rewind Anything")
    title_lbl.add_css_class("sios-rewind-title")
    title_lbl.set_halign(Gtk.Align.START)
    sub_lbl = Gtk.Label(label="Scrub back to any moment — newer personal files stay safe by default.")
    sub_lbl.add_css_class("sios-rewind-subtitle")
    sub_lbl.set_halign(Gtk.Align.START)
    title_box.append(title_lbl)
    title_box.append(sub_lbl)
    title_box.set_hexpand(True)
    hdr.append(title_box)

    snap_btn = Gtk.Button(label="+ Snapshot now")
    snap_btn.add_css_class("sios-pill-btn")
    hdr.append(snap_btn)

    undo_rw_btn = Gtk.Button(label="Undo last rewind")
    undo_rw_btn.add_css_class("sios-pill-btn")
    hdr.append(undo_rw_btn)
    root.append(hdr)

    # Scope filter pills
    scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    scope_defs = [
        ("whole_system", "Whole PC"),
        ("home", "Files"),
        ("settings", "Settings"),
        ("app", "Apps"),
        ("sios_actions", "SiOS actions"),
    ]
    scope_btns: dict[str, Any] = {}
    for sc_key, sc_label in scope_defs:
        b = Gtk.Button(label=sc_label)
        b.add_css_class("sios-pill-btn-accent" if sc_key == "whole_system" else "sios-pill-btn")
        scope_btns[sc_key] = b
        scope_row.append(b)

    keep_switch_lbl = Gtk.Label(label="Keep newer personal files")
    keep_switch_lbl.add_css_class("sios-rewind-subtitle")
    keep_switch_lbl.set_margin_start(18)
    keep_switch = Gtk.Switch()
    keep_switch.set_active(True)
    keep_switch.set_valign(Gtk.Align.CENTER)
    scope_row.append(keep_switch_lbl)
    scope_row.append(keep_switch)
    root.append(scope_row)

    # Scrubbable glass timeline bar
    scrubber_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    scrubber_card.add_css_class("sios-rewind-scrubber-card")
    scrub_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    scrub_lbl = Gtk.Label(label="Timeline scrubber")
    scrub_lbl.add_css_class("sios-helper-title")
    scrub_lbl.set_halign(Gtk.Align.START)
    scrub_lbl.set_hexpand(True)
    scrub_point_lbl = Gtk.Label(label="No snapshots yet")
    scrub_point_lbl.add_css_class("sios-rewind-time-badge")
    scrub_top.append(scrub_lbl)
    scrub_top.append(scrub_point_lbl)
    scrubber_card.append(scrub_top)

    scrubber = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
    scrubber.set_draw_value(False)
    scrubber.set_hexpand(True)
    scrubber_card.append(scrubber)
    root.append(scrubber_card)

    # Main split: timeline event list (left) + live preview card (right)
    body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
    body.set_vexpand(True)

    scroll = Gtk.ScrolledWindow()
    scroll.set_hexpand(True)
    scroll.set_vexpand(True)
    events_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    scroll.set_child(events_box)
    body.append(scroll)

    preview_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    preview_card.add_css_class("sios-rewind-preview-card")
    preview_card.set_size_request(390, -1)

    pv_title = Gtk.Label(label="Preview")
    pv_title.add_css_class("sios-helper-title")
    pv_title.set_halign(Gtk.Align.START)
    preview_card.append(pv_title)

    pv_summary = Gtk.Label(label="Select a moment on the timeline to preview changes.")
    pv_summary.set_wrap(True)
    pv_summary.set_halign(Gtk.Align.START)
    preview_card.append(pv_summary)

    pv_details = Gtk.Label(label="")
    pv_details.add_css_class("sios-rewind-subtitle")
    pv_details.set_wrap(True)
    pv_details.set_halign(Gtk.Align.START)
    pv_details.set_vexpand(True)
    preview_card.append(pv_details)

    status_lbl = Gtk.Label(label="")
    status_lbl.add_css_class("sios-rewind-time-badge")
    status_lbl.set_wrap(True)
    status_lbl.set_halign(Gtk.Align.START)
    preview_card.append(status_lbl)

    rewind_btn = Gtk.Button(label="Rewind to this point")
    rewind_btn.add_css_class("sios-pill-btn-accent")
    preview_card.append(rewind_btn)

    body.append(preview_card)
    root.append(body)

    def _clear(box: Any) -> None:
        c = box.get_first_child()
        while c is not None:
            nxt = c.get_next_sibling()
            box.remove(c)
            c = nxt

    def _update_preview() -> None:
        snaps = state["snaps"]
        if not snaps:
            pv_summary.set_text("No snapshots yet. Click '+ Snapshot now' to capture a baseline.")
            pv_details.set_text("")
            scrub_point_lbl.set_text("0 snapshots")
            rewind_btn.set_sensitive(False)
            state["preview"] = None
            return
        idx = max(0, min(int(state["selected_idx"]), len(snaps) - 1))
        target_snap = snaps[idx]
        scrub_point_lbl.set_text(f"{target_snap.timestamp} — {target_snap.label}")
        pv: RewindPreview = eng.preview(
            target_snap.id,
            scope=state["scope"],
            keep_newer_files=state["keep_newer"],
        )
        state["preview"] = pv
        pv_summary.set_text(pv.summary)
        lines = [
            f"Target: {pv.target_timestamp}",
            f"Scope: {pv.scope.replace('_', ' ')}",
            f"Files to restore: {len(pv.files_to_restore)}",
            f"Newer personal files kept: {len(pv.files_kept_newer)}",
            f"Settings to revert: {len(pv.settings_changed)}",
            f"Actions to undo: {len(pv.journal_ids_to_undo)}",
            "Protected core & boot: untouched (watchdog active)",
        ]
        pv_details.set_text("\n".join(lines))
        rewind_btn.set_sensitive(True)

    def refresh() -> None:
        snaps = eng.store.load_index()
        state["snaps"] = snaps
        events: list[TimelineEvent] = build_timeline(eng.store, limit=40, scope_filter=state["scope"])
        state["events"] = events

        if len(snaps) > 1:
            scrubber.set_range(0, len(snaps) - 1)
            if state["selected_idx"] >= len(snaps):
                state["selected_idx"] = max(0, len(snaps) - 2)
            scrubber.set_value(state["selected_idx"])
        else:
            scrubber.set_range(0, 1)
            state["selected_idx"] = 0
            scrubber.set_value(0)

        _clear(events_box)
        if not events:
            empty = Gtk.Label(label="No timeline events yet.")
            empty.add_css_class("sios-rewind-subtitle")
            events_box.append(empty)
        else:
            selected_snap_id = snaps[state["selected_idx"]].id if snaps else ""
            for ev in events[:24]:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                is_sel = ev.snapshot_id and ev.snapshot_id == selected_snap_id
                row.add_css_class("sios-rewind-event-selected" if is_sel else "sios-rewind-event-row")
                t_lbl = Gtk.Label(label=ev.time_local)
                t_lbl.add_css_class("sios-rewind-time-badge")
                t_lbl.set_size_request(110, -1)
                t_lbl.set_halign(Gtk.Align.START)
                row.append(t_lbl)

                s_lbl = Gtk.Label(label=ev.summary)
                s_lbl.set_halign(Gtk.Align.START)
                s_lbl.set_hexpand(True)
                s_lbl.set_wrap(True)
                row.append(s_lbl)

                if ev.kind == "snapshot":
                    pick = Gtk.Button(label="Select")
                    pick.add_css_class("sios-subtle-pill")
                    snap_idx = next((i for i, s in enumerate(snaps) if s.id == ev.snapshot_id), 0)
                    pick.connect("clicked", lambda _b, i=snap_idx: _select_idx(i))
                    row.append(pick)
                events_box.append(row)
        _update_preview()

    def _select_idx(i: int) -> None:
        state["selected_idx"] = i
        scrubber.set_value(i)
        refresh()

    def _on_scrubber_changed(sc: Any) -> None:
        val = int(round(sc.get_value()))
        if val != state["selected_idx"] and state["snaps"]:
            state["selected_idx"] = max(0, min(val, len(state["snaps"]) - 1))
            _update_preview()

    scrubber.connect("value-changed", _on_scrubber_changed)

    def _set_scope(sc_key: str) -> None:
        state["scope"] = sc_key
        for k, b in scope_btns.items():
            b.remove_css_class("sios-pill-btn-accent")
            b.remove_css_class("sios-pill-btn")
            b.add_css_class("sios-pill-btn-accent" if k == sc_key else "sios-pill-btn")
        refresh()

    for sc_key, btn in scope_btns.items():
        btn.connect("clicked", lambda _b, k=sc_key: _set_scope(k))

    def _on_keep_toggle(sw: Any, _pspec: Any) -> None:
        state["keep_newer"] = bool(sw.get_active())
        _update_preview()

    keep_switch.connect("notify::active", _on_keep_toggle)

    def _on_snapshot_now(_b: Any) -> None:
        meta = eng.snapshot(trigger="manual", label="Manual snapshot from Timeline")
        status_lbl.set_text(f"Saved snapshot {meta.id}" if meta else "Snapshot skipped (low disk space).")
        refresh()

    snap_btn.connect("clicked", _on_snapshot_now)

    def _on_do_rewind(_b: Any) -> None:
        pv = state.get("preview")
        if pv is None:
            return
        res = eng.execute(pv)
        status_lbl.set_text(res.message)
        refresh()

    rewind_btn.connect("clicked", _on_do_rewind)

    def _on_undo_rewind(_b: Any) -> None:
        res = eng.undo_last_rewind()
        status_lbl.set_text(res.message)
        refresh()

    undo_rw_btn.connect("clicked", _on_undo_rewind)

    refresh()
    return root, refresh
