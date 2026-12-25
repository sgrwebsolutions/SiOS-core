"""Breath evolved GTK4 Game Library Cards (ADR 0043).

Clean typographic cards with Play & Uninstall actions, hardware preset badge,
and store/Proton info. Zero mascots, zero clutter.
"""

from __future__ import annotations

from typing import Any, Callable

from sios.games.pipeline import GameLibraryEntry


def format_card_model(entry: GameLibraryEntry) -> dict[str, str]:
    """UI-agnostic card data model (works both headless and in GTK4)."""
    return {
        "slug": entry.slug,
        "title": entry.title,
        "subtitle": f"{entry.store.upper()} · {entry.proton_version} · {entry.preset.title()} ({entry.upscaler})",
        "badge": entry.protondb_tier.upper(),
    }


def build_game_library_widget(
    entries: list[GameLibraryEntry],
    *,
    on_play: Callable[[str], None] | None = None,
    on_uninstall: Callable[[str], None] | None = None,
) -> Any:
    """Build a GTK4 FlowBox of clean Breath game cards."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    flow = Gtk.FlowBox()
    flow.set_valign(Gtk.Align.START)
    flow.set_max_children_per_line(3)
    flow.set_column_spacing(14)
    flow.set_row_spacing(14)
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.add_css_class("sios-game-library")

    for entry in entries:
        model = format_card_model(entry)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        card.add_css_class("sios-game-card")
        card.set_size_request(240, 110)

        title = Gtk.Label(label=model["title"], xalign=0.0)
        title.add_css_class("sios-game-title")
        sub = Gtk.Label(label=model["subtitle"], xalign=0.0)
        sub.add_css_class("sios-game-subtitle")

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_play = Gtk.Button(label="Play")
        btn_play.add_css_class("suggested-action")
        if on_play is not None:
            btn_play.connect("clicked", lambda _b, s=entry.slug: on_play(s))
        btn_rm = Gtk.Button(label="Uninstall")
        if on_uninstall is not None:
            btn_rm.connect("clicked", lambda _b, s=entry.slug: on_uninstall(s))

        actions.append(btn_play)
        actions.append(btn_rm)
        card.append(title)
        card.append(sub)
        card.append(actions)
        flow.append(card)

    return flow
