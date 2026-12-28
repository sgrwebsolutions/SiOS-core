"""Breath evolved scrubbable Rewind Timeline view (GTK4)."""

from __future__ import annotations

from datetime import datetime, timedelta
import re
import threading
from typing import Any, Callable

from sios.rewind.engine import RewindEngine, RewindPreview
from sios.rewind.timeline import TimelineEvent, build_timeline

_SCOPE_LABELS: dict[str, str] = {
    "whole_system": "Whole PC",
    "home": "Personal files",
    "settings": "Settings",
    "app": "Apps",
    "sios_actions": "SiOS actions",
    "folder": "Folder",
    "file": "File",
}

_TRIGGER_LABELS: dict[str, str] = {
    "manual": "Manual snapshot",
    "pre_rewind": "Saved before rewind",
    "pre_memory_mutation": "Saved before memory change",
    "scheduled": "Automatic snapshot",
    "auto": "Automatic snapshot",
    "boot": "Startup snapshot",
    "pre_install": "Saved before install",
    "pre_update": "Saved before update",
}

_SNAP_ID_RE = re.compile(r"\b(?:snap[_-][a-zA-Z0-9_-]{4,}|\d{8}T\d{6}Z-[a-zA-Z0-9_-]+)\b")
_RAW_SLUG_RE = re.compile(r"\b(whole_system|sios_actions|pre_rewind|pre_memory_mutation|pre_install|pre_update)\b")


REWIND_CSS = """
.sios-rewind-header {
  background: rgba(255, 255, 255, 0.76);
  border: 1.5px solid rgba(255, 255, 255, 0.94);
  border-radius: 26px;
  box-shadow: 0 12px 28px rgba(84, 92, 130, 0.11);
  padding: 12px 20px;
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
  background: linear-gradient(135deg, rgba(255, 255, 255, 0.82), rgba(236, 244, 255, 0.78));
  border: 1.5px solid rgba(255, 255, 255, 0.96);
  border-radius: 24px;
  box-shadow: 0 14px 32px rgba(84, 92, 130, 0.12);
  padding: 14px 20px;
}

.sios-rewind-event-row {
  background: rgba(255, 255, 255, 0.74);
  border: 1px solid rgba(255, 255, 255, 0.92);
  border-radius: 16px;
  padding: 10px 14px;
}

.sios-rewind-event-selected {
  background: rgba(226, 238, 255, 0.92);
  border: 1.5px solid rgba(108, 146, 248, 0.78);
  border-radius: 16px;
  padding: 10px 14px;
}

.sios-rewind-preview-card {
  background: rgba(255, 255, 255, 0.88);
  border: 1.5px solid rgba(255, 255, 255, 0.98);
  border-radius: 22px;
  box-shadow: 0 14px 32px rgba(84, 92, 130, 0.13);
  padding: 14px 18px;
}

.sios-rewind-time-badge {
  font-size: 12px;
  font-weight: 700;
  color: #4f67d6;
}

.sios-rewind-confirm-box {
  background: rgba(244, 247, 255, 0.92);
  border: 1px solid rgba(108, 146, 248, 0.45);
  border-radius: 14px;
  padding: 10px 12px;
}
"""


def _friendly_scope(scope: str) -> str:
    key = str(scope or "whole_system").strip().lower()
    return _SCOPE_LABELS.get(key, key.replace("_", " ").capitalize())


def _friendly_timestamp(ts: str) -> str:
    raw = str(ts or "").strip()
    if not raw:
        return "Earlier moment"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        now = datetime.now().astimezone()
        if dt.date() == now.date():
            return f"Today at {dt.strftime('%H:%M')}"
        if dt.date() == (now - timedelta(days=1)).date():
            return f"Yesterday at {dt.strftime('%H:%M')}"
        return dt.strftime("%b %d, %H:%M")
    except (ValueError, TypeError, OverflowError):
        return raw[:16].replace("T", " ")


def _sanitize_plain_english(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = _SNAP_ID_RE.sub("this snapshot", cleaned)

    def _repl_slug(match: re.Match[str]) -> str:
        slug = match.group(1)
        if slug in _SCOPE_LABELS:
            return _SCOPE_LABELS[slug]
        return _TRIGGER_LABELS.get(slug, slug.replace("_", " "))

    return _RAW_SLUG_RE.sub(_repl_slug, cleaned)


def _friendly_snap_label(label: str, trigger: str = "") -> str:
    raw = str(label or "").strip()
    if raw:
        return _sanitize_plain_english(raw)
    trig = str(trigger or "").strip().lower()
    return _TRIGGER_LABELS.get(trig, "Saved moment")


def _default_rewind_confirm(*, action: str, target: str, summary: str) -> bool:
    """Fail-closed out-of-band native approval for destructive rewind actions."""
    try:
        from sios.ui.approval_dialog import NativeApprovalVerifier

        verifier = NativeApprovalVerifier(allow_tty_fallback=False)
        decision = verifier.verify(action=action, target=target, summary=summary)
        return bool(getattr(decision, "approved", False))
    except Exception:
        return False


def _run_confirm_gate(
    confirm_fn: Callable[..., bool],
    *,
    action: str,
    target: str,
    summary: str,
    on_result: Callable[[bool], None],
) -> None:
    """Run fail-closed confirmation off-thread when a GLib loop is active."""
    use_thread = False
    glib_mod: Any = None
    try:
        from gi.repository import GLib  # type: ignore[import-not-found]

        if GLib.main_depth() > 0:
            use_thread = True
            glib_mod = GLib
    except Exception:
        use_thread = False

    def _invoke() -> bool:
        try:
            return bool(confirm_fn(action=action, target=target, summary=summary))
        except TypeError:
            try:
                return bool(confirm_fn(summary))
            except Exception:
                return False
        except Exception:
            return False

    if not use_thread:
        on_result(_invoke())
        return

    def _worker() -> None:
        approved = _invoke()
        glib_mod.idle_add(lambda: (on_result(approved), False)[1])

    threading.Thread(target=_worker, daemon=True).start()


def _clear_children(box: Any) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _build_rewind_header(Gtk: Any, on_back: Callable[[], None]) -> tuple[Any, Any, Any]:
    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    hdr.add_css_class("sios-rewind-header")

    back_btn = Gtk.Button(label="← Back")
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
    sub_lbl.set_wrap(True)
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
    return hdr, snap_btn, undo_rw_btn


def _build_rewind_scope_row(Gtk: Any) -> tuple[Any, dict[str, Any], Any]:
    scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    scope_defs = (
        ("whole_system", "Whole PC"),
        ("home", "Files"),
        ("settings", "Settings"),
        ("app", "Apps"),
        ("sios_actions", "SiOS actions"),
    )
    scope_btns: dict[str, Any] = {}
    for sc_key, sc_label in scope_defs:
        b = Gtk.Button(label=sc_label)
        b.add_css_class("sios-pill-btn-accent" if sc_key == "whole_system" else "sios-pill-btn")
        scope_btns[sc_key] = b
        scope_row.append(b)

    spacer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
    spacer.set_hexpand(True)
    scope_row.append(spacer)

    keep_switch_lbl = Gtk.Label(label="Keep newer files")
    keep_switch_lbl.add_css_class("sios-rewind-subtitle")
    keep_switch_lbl.set_tooltip_text("Keep newer personal files safe when rewinding")
    keep_switch = Gtk.Switch()
    keep_switch.set_active(True)
    keep_switch.set_valign(Gtk.Align.CENTER)
    scope_row.append(keep_switch_lbl)
    scope_row.append(keep_switch)
    return scope_row, scope_btns, keep_switch


def _build_rewind_scrubber_card(Gtk: Any) -> tuple[Any, Any, Any]:
    scrubber_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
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
    return scrubber_card, scrub_point_lbl, scrubber


def _populate_rewind_confirm_box(
    Gtk: Any,
    confirm_box: Any,
    status_lbl: Any,
    state: dict[str, Any],
    gate_fn: Callable[..., bool],
    *,
    prompt_text: str,
    confirm_label: str,
    action: str,
    target: str,
    on_approved: Callable[[], None],
) -> None:
    if state["busy"]:
        return
    _clear_children(confirm_box)
    msg = Gtk.Label(label=prompt_text)
    msg.set_wrap(True)
    msg.set_halign(Gtk.Align.START)
    confirm_box.append(msg)

    btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    yes_btn = Gtk.Button(label=confirm_label)
    yes_btn.add_css_class("sios-pill-btn-accent")
    cancel_btn = Gtk.Button(label="Cancel")
    cancel_btn.add_css_class("sios-pill-btn")

    def _hide() -> None:
        _clear_children(confirm_box)
        confirm_box.set_visible(False)

    def _on_cancel(_b: Any) -> None:
        _hide()
        status_lbl.set_text("Rewind cancelled — nothing was changed.")

    def _on_yes(_b: Any) -> None:
        if state["busy"]:
            return
        state["busy"] = True
        yes_btn.set_sensitive(False)
        cancel_btn.set_sensitive(False)
        status_lbl.set_text("Waiting for confirmation…")

        def _after(approved: bool) -> None:
            state["busy"] = False
            _hide()
            if not approved:
                status_lbl.set_text("Rewind cancelled — nothing was changed.")
                return
            on_approved()

        _run_confirm_gate(gate_fn, action=action, target=target, summary=prompt_text, on_result=_after)

    yes_btn.connect("clicked", _on_yes)
    cancel_btn.connect("clicked", _on_cancel)
    btn_row.append(yes_btn)
    btn_row.append(cancel_btn)
    confirm_box.append(btn_row)
    confirm_box.set_visible(True)


def _build_rewind_preview_card(Gtk: Any) -> dict[str, Any]:
    preview_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    preview_card.add_css_class("sios-rewind-preview-card")
    preview_card.set_size_request(330, -1)
    preview_card.set_hexpand(False)

    pv_title = Gtk.Label(label="Preview")
    pv_title.add_css_class("sios-helper-title")
    pv_title.set_halign(Gtk.Align.START)
    preview_card.append(pv_title)

    pv_summary = Gtk.Label(label="Select a moment on the timeline to preview changes.")
    pv_summary.set_wrap(True)
    pv_summary.set_halign(Gtk.Align.START)
    preview_card.append(pv_summary)

    pv_scroll = Gtk.ScrolledWindow()
    pv_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    pv_scroll.set_vexpand(True)
    pv_details = Gtk.Label(label="")
    pv_details.add_css_class("sios-rewind-subtitle")
    pv_details.set_wrap(True)
    pv_details.set_halign(Gtk.Align.START)
    pv_details.set_valign(Gtk.Align.START)
    pv_scroll.set_child(pv_details)
    preview_card.append(pv_scroll)

    confirm_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    confirm_box.add_css_class("sios-rewind-confirm-box")
    confirm_box.set_visible(False)
    preview_card.append(confirm_box)

    status_lbl = Gtk.Label(label="")
    status_lbl.add_css_class("sios-rewind-time-badge")
    status_lbl.set_wrap(True)
    status_lbl.set_halign(Gtk.Align.START)
    preview_card.append(status_lbl)

    rewind_btn = Gtk.Button(label="Rewind to this point")
    rewind_btn.add_css_class("sios-pill-btn-accent")
    preview_card.append(rewind_btn)

    return {
        "card": preview_card,
        "summary": pv_summary,
        "details": pv_details,
        "confirm_box": confirm_box,
        "status": status_lbl,
        "rewind_btn": rewind_btn,
    }


def _render_rewind_events(
    Gtk: Any,
    events_box: Any,
    events: list[TimelineEvent],
    snaps: list[Any],
    selected_idx: int,
    on_select: Callable[[int], None],
) -> None:
    _clear_children(events_box)
    if not events:
        empty = Gtk.Label(label="No timeline events yet.")
        empty.add_css_class("sios-rewind-subtitle")
        events_box.append(empty)
        return

    selected_snap_id = snaps[selected_idx].id if snaps else ""
    for ev in events[:24]:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        is_sel = bool(ev.snapshot_id and ev.snapshot_id == selected_snap_id)
        row.add_css_class("sios-rewind-event-selected" if is_sel else "sios-rewind-event-row")
        t_lbl = Gtk.Label(label=ev.time_local)
        t_lbl.add_css_class("sios-rewind-time-badge")
        t_lbl.set_size_request(104, -1)
        t_lbl.set_halign(Gtk.Align.START)
        row.append(t_lbl)

        s_lbl = Gtk.Label(label=_sanitize_plain_english(ev.summary) or "Saved moment")
        s_lbl.set_halign(Gtk.Align.START)
        s_lbl.set_hexpand(True)
        s_lbl.set_wrap(True)
        row.append(s_lbl)

        if ev.kind == "snapshot":
            pick = Gtk.Button(label="Select")
            pick.add_css_class("sios-subtle-pill")
            snap_idx = next((i for i, s in enumerate(snaps) if s.id == ev.snapshot_id), 0)
            pick.connect("clicked", lambda _b, i=snap_idx: on_select(i))
            row.append(pick)
        events_box.append(row)


def build_rewind_screen(
    Gtk: Any,
    *,
    on_back: Callable[[], None],
    engine: RewindEngine | None = None,
    confirm_fn: Callable[..., bool] | None = None,
) -> tuple[Any, Callable[[], None]]:
    """Build the Breath evolved scrubbable Rewind timeline screen.

    Returns (root_widget, refresh_fn).
    """
    eng = engine or RewindEngine()
    gate_fn = confirm_fn or _default_rewind_confirm
    state: dict[str, Any] = {
        "scope": "whole_system",
        "keep_newer": True,
        "events": [],
        "snaps": [],
        "selected_idx": 0,
        "preview": None,
        "busy": False,
    }

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    root.set_margin_top(14)
    root.set_margin_bottom(16)
    root.set_margin_start(20)
    root.set_margin_end(20)

    hdr, snap_btn, undo_rw_btn = _build_rewind_header(Gtk, on_back)
    root.append(hdr)

    scope_row, scope_btns, keep_switch = _build_rewind_scope_row(Gtk)
    root.append(scope_row)

    scrubber_card, scrub_point_lbl, scrubber = _build_rewind_scrubber_card(Gtk)
    root.append(scrubber_card)

    body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
    body.set_vexpand(True)

    scroll = Gtk.ScrolledWindow()
    scroll.set_hexpand(True)
    scroll.set_vexpand(True)
    events_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    scroll.set_child(events_box)
    body.append(scroll)

    pv_ui = _build_rewind_preview_card(Gtk)
    pv_summary = pv_ui["summary"]
    pv_details = pv_ui["details"]
    confirm_box = pv_ui["confirm_box"]
    status_lbl = pv_ui["status"]
    rewind_btn = pv_ui["rewind_btn"]
    body.append(pv_ui["card"])
    root.append(body)

    def _hide_confirm() -> None:
        _clear_children(confirm_box)
        confirm_box.set_visible(False)

    def _show_inline_confirm(
        *,
        prompt_text: str,
        confirm_label: str,
        action: str,
        target: str,
        on_approved: Callable[[], None],
    ) -> None:
        _populate_rewind_confirm_box(
            Gtk,
            confirm_box,
            status_lbl,
            state,
            gate_fn,
            prompt_text=prompt_text,
            confirm_label=confirm_label,
            action=action,
            target=target,
            on_approved=on_approved,
        )

    def _update_preview() -> None:
        _hide_confirm()
        snaps = state["snaps"]
        if not snaps:
            pv_summary.set_text("No snapshots yet. Click '+ Snapshot now' to save a starting point.")
            pv_details.set_text("")
            scrub_point_lbl.set_text("0 snapshots")
            rewind_btn.set_sensitive(False)
            state["preview"] = None
            return
        idx = max(0, min(int(state["selected_idx"]), len(snaps) - 1))
        target_snap = snaps[idx]
        scrub_point_lbl.set_text(
            f"{_friendly_timestamp(target_snap.timestamp)} — {_friendly_snap_label(target_snap.label, target_snap.trigger)}"
        )
        pv: RewindPreview = eng.preview(
            target_snap.id,
            scope=state["scope"],
            keep_newer_files=state["keep_newer"],
        )
        state["preview"] = pv
        pv_summary.set_text(_sanitize_plain_english(pv.summary))
        lines = [
            f"Moment: {_friendly_timestamp(pv.target_timestamp)}",
            f"Scope: {_friendly_scope(pv.scope)}",
            f"Files to restore: {len(pv.files_to_restore)}",
            f"Newer files kept safe: {len(pv.files_kept_newer)}",
        ]
        if pv.settings_changed:
            lines.append("Settings will return to this moment.")
        if pv.journal_ids_to_undo:
            lines.append(f"SiOS actions to undo: {len(pv.journal_ids_to_undo)}")
        pv_details.set_text("\n".join(lines))
        rewind_btn.set_sensitive(True)

    def _select_idx(i: int) -> None:
        state["selected_idx"] = i
        scrubber.set_value(i)
        refresh()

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
        _render_rewind_events(Gtk, events_box, events, snaps, state["selected_idx"], _select_idx)
        _update_preview()

    def _on_scrubber_changed(sc: Any) -> None:
        val = int(round(sc.get_value()))
        if val != state["selected_idx"] and state["snaps"]:
            state["selected_idx"] = max(0, min(val, len(state["snaps"]) - 1))
            _update_preview()

    def _set_scope(sc_key: str) -> None:
        state["scope"] = sc_key
        for k, b in scope_btns.items():
            b.remove_css_class("sios-pill-btn-accent")
            b.remove_css_class("sios-pill-btn")
            b.add_css_class("sios-pill-btn-accent" if k == sc_key else "sios-pill-btn")
        refresh()

    def _on_snapshot_now(_b: Any) -> None:
        meta = eng.snapshot(trigger="manual", label="Manual snapshot")
        status_lbl.set_text(
            "Saved a new snapshot of this moment." if meta else "Snapshot skipped (low disk space)."
        )
        refresh()

    def _on_do_rewind(_b: Any) -> None:
        pv = state.get("preview")
        if pv is None:
            return
        when = _friendly_timestamp(pv.target_timestamp)
        scope_txt = _friendly_scope(pv.scope)
        keep_note = " Newer personal files stay safe." if pv.keep_newer_files else ""
        prompt = f"Rewind {scope_txt} back to {when}?{keep_note}"
        _show_inline_confirm(
            prompt_text=prompt,
            confirm_label="Confirm rewind",
            action="rewind_restore",
            target=f"{scope_txt} ({when})",
            on_approved=lambda: (
                status_lbl.set_text(_sanitize_plain_english(eng.execute(pv).message) or "Rewind finished."),
                refresh(),
            ),
        )

    def _on_undo_rewind(_b: Any) -> None:
        _show_inline_confirm(
            prompt_text="Undo the most recent rewind and return to how things were right before it?",
            confirm_label="Confirm undo",
            action="rewind_undo",
            target="last_rewind",
            on_approved=lambda: (
                status_lbl.set_text(_sanitize_plain_english(eng.undo_last_rewind().message) or "Last rewind undone."),
                refresh(),
            ),
        )

    scrubber.connect("value-changed", _on_scrubber_changed)
    for sc_key, btn in scope_btns.items():
        btn.connect("clicked", lambda _b, k=sc_key: _set_scope(k))
    keep_switch.connect("notify::active", lambda sw, _p: (state.__setitem__("keep_newer", bool(sw.get_active())), _update_preview()))
    snap_btn.connect("clicked", _on_snapshot_now)
    rewind_btn.connect("clicked", _on_do_rewind)
    undo_rw_btn.connect("clicked", _on_undo_rewind)

    refresh()
    return root, refresh
