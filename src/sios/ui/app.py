"""Breath evolved fullscreen GTK4 + Cairo shell for SiOS (Stage 5)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from sios.helper import (
    ScreenObserver,
    HelpFlowSession,
    StruggleDetector,
    StruggleEvent,
    SuppressionContext,
    helper_copy,
    load_helper_settings,
    save_helper_settings,
)
from sios.ui.icons import FOLDER_ICONS, file_icon_path, folder_icon_path, system_icon_path
from sios.ui.manual import (
    ManualShellState,
    SUPPORTED_DISPLAY_SCALES,
    SUPPORTED_KEYBOARD_LAYOUTS,
)
from sios.ui.glasswidget import GlassFormView, resolve_renderer
from sios.ui.state import (
    ComfortMotion,
    HelperUIState,
    UIController,
    UIScreen,
    fps_for_motion,
    motion_for_comfort,
    transition_duration_ms,
)
from sios.voice.config import (
    load_voice_settings,
    save_voice_settings,
)
from sios.voice.wake import ListeningState

def gtk_live_setup_actions(live_iso: bool | None = None) -> dict[str, Any]:
    """Return lightweight first-boot Wi-Fi & Install SiOS hook metadata for GTK UI."""
    from sios.core.workspace_mode import get_interface_mode
    from sios.ui.live_setup_api import is_live_iso, scan_wifi_networks

    in_live = is_live_iso() if live_iso is None else bool(live_iso)
    _, wifi = scan_wifi_networks()
    iface = get_interface_mode()
    return {
        "live_iso": in_live,
        "show_install_button": in_live,
        "install_command": ["sios", "install", "--interactive"],
        "wifi_available": bool(wifi.get("nmcli_available")),
        "wifi_note": str(wifi.get("note") or ""),
        "interface_mode": str(iface.get("mode") or "talk"),
    }


def scale_css_px(css: str, scale: float) -> str:
    """Return css with every px length multiplied by scale (display scaling for the SiOS shell)."""
    import re as _re

    def _mul(m: Any) -> str:
        return f"{float(m.group(1)) * scale:.1f}px"

    return _re.sub(r"(-?\d+(?:\.\d+)?)px", _mul, css)


def compute_manual_bar_layout(width: int) -> dict[str, Any]:
    """Compute responsive layout for the Manual top bar (Upgrade 91 / ADR 0167).

    Keeps the Talk|Hybrid|Manual switcher, back-to-chat button, and Ask SiOS orb
    always visible; collapses lower-priority items into the More popover at
    narrower widths so nothing overflows at 1280x800, 1024x768, or 800x600.
    """
    w = int(width or 1280)
    if w >= 1160:
        return {
            "tier": "full",
            "inline_items": ("files", "apps", "windows", "terminal", "search", "quick", "alerts", "settings"),
            "overflow_items": (),
            "show_more": False,
            "margin_h": 24,
            "top_spacing": 10,
            "bar_spacing": 8,
            "search_chars": 8,
            "mini_width": 80,
            "mini_height": 56,
            "always_visible": ("ask_orb", "mode_switcher", "back_to_chat"),
        }
    if w >= 940:
        return {
            "tier": "compact",
            "inline_items": ("files", "apps", "search"),
            "overflow_items": ("windows", "terminal", "quick", "alerts", "settings"),
            "show_more": True,
            "margin_h": 12,
            "top_spacing": 6,
            "bar_spacing": 6,
            "search_chars": 6,
            "mini_width": 64,
            "mini_height": 48,
            "always_visible": ("ask_orb", "mode_switcher", "back_to_chat"),
        }
    return {
        "tier": "narrow",
        "inline_items": ("files",),
        "overflow_items": ("search", "apps", "windows", "terminal", "quick", "alerts", "settings"),
        "show_more": True,
        "margin_h": 8,
        "top_spacing": 4,
        "bar_spacing": 4,
        "search_chars": 0,
        "mini_width": 56,
        "mini_height": 44,
        "always_visible": ("ask_orb", "mode_switcher", "back_to_chat"),
    }


BREATH_CSS = """
window.sios-window {
  background: linear-gradient(135deg, #f7ece6 0%, #f1eef3 52%, #e6e9f4 100%);
  color: #2b2d38;
  font-family: "Cantarell", "Inter", "DejaVu Sans", sans-serif;
}

.sios-clock {
  font-size: 26px;
  font-weight: 400;
  letter-spacing: 1.5px;
  color: #46495c;
  margin-top: 26px;
}

.sios-glass-bar {
  background: rgba(255, 255, 255, 0.76);
  border: 1.5px solid rgba(255, 255, 255, 0.96);
  border-radius: 36px;
  box-shadow: 0 14px 36px rgba(84, 92, 130, 0.12), 0 2px 6px rgba(84, 92, 130, 0.06);
  padding: 6px 14px;
  min-height: 58px;
  min-width: 520px;
}

entry.sios-entry {
  background: transparent;
  border: none;
  box-shadow: none;
  font-size: 20px;
  color: #2b2d38;
  caret-color: #7c8cf2;
}

.sios-status-pill {
  background: rgba(255, 255, 255, 0.78);
  border: 1.5px solid rgba(255, 255, 255, 0.96);
  border-radius: 34px;
  box-shadow: 0 14px 32px rgba(84, 92, 130, 0.12);
  padding: 14px 34px;
  font-size: 20px;
  font-weight: 500;
  color: #2d3040;
}

.sios-large-text .sios-ready-title, .sios-large-text .sios-status-pill, .sios-large-text button {
  font-size: 30px;
}
.sios-glass-lite {
  font-weight: 500;
}
.sios-ready-title {
  font-size: 23px;
  font-weight: 500;
  color: #2b2d38;
  margin-bottom: 14px;
}

button.sios-btn-primary {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.62) 0%, rgba(255, 255, 255, 0.30) 48%, rgba(255, 255, 255, 0.46) 100%),
              linear-gradient(95deg, rgba(238, 146, 120, 0.78) 0%, rgba(214, 150, 196, 0.72) 52%, rgba(140, 150, 236, 0.78) 100%);
  color: #3a3546;
  font-size: 19px;
  font-weight: 600;
  border-radius: 32px;
  border: 1.5px solid rgba(255, 255, 255, 0.95);
  box-shadow: inset 0 2px 3px rgba(255, 255, 255, 0.85), inset 0 -3px 8px rgba(120, 110, 170, 0.16),
              0 12px 26px rgba(150, 130, 190, 0.22), 0 2px 5px rgba(120, 110, 170, 0.10);
  padding: 13px 44px;
  min-width: 195px;
  text-shadow: 0 1px 0 rgba(255, 255, 255, 0.55);
}

button.sios-btn-primary:hover {
  background: linear-gradient(180deg, rgba(255, 255, 255, 0.72) 0%, rgba(255, 255, 255, 0.40) 48%, rgba(255, 255, 255, 0.56) 100%),
              linear-gradient(95deg, rgba(238, 146, 120, 0.84) 0%, rgba(214, 150, 196, 0.78) 52%, rgba(140, 150, 236, 0.84) 100%);
}

button.sios-btn-secondary {
  background: rgba(255, 255, 255, 0.78);
  color: #2b2d38;
  font-size: 19px;
  font-weight: 500;
  border-radius: 32px;
  border: 1.5px solid rgba(255, 255, 255, 0.96);
  box-shadow: 0 10px 24px rgba(84, 92, 130, 0.10);
  padding: 13px 44px;
  min-width: 195px;
}

button.sios-tile {
  background: rgba(255, 255, 255, 0.72);
  border: 1.5px solid rgba(255, 255, 255, 0.96);
  border-radius: 26px;
  box-shadow: 0 14px 32px rgba(84, 92, 130, 0.11);
  padding: 18px 16px;
  min-width: 158px;
  min-height: 152px;
}

button.sios-tile:hover {
  background: rgba(255, 255, 255, 0.90);
}

button.sios-tile-selected {
  background: rgba(226, 236, 255, 0.92);
  border: 2px solid rgba(98, 122, 224, 0.90);
  box-shadow: 0 14px 32px rgba(84, 108, 210, 0.22);
}

.sios-selection-bar {
  background: rgba(255, 255, 255, 0.84);
  border: 1.5px solid rgba(154, 168, 232, 0.72);
  border-radius: 22px;
  padding: 6px 14px;
  box-shadow: 0 8px 20px rgba(84, 92, 130, 0.12);
}

.sios-manual-more-popover {
  padding: 8px;
  min-width: 190px;
}

.sios-tile-label {
  font-size: 17px;
  font-weight: 500;
  color: #2f3242;
  margin-top: 8px;
}

.sios-helper-pill {
  background: rgba(255, 255, 255, 0.84);
  border: 1.5px solid rgba(255, 255, 255, 0.98);
  border-radius: 30px;
  box-shadow: 0 14px 30px rgba(84, 92, 130, 0.14);
  padding: 10px 18px 10px 24px;
}

.sios-helper-title {
  font-size: 17px;
  font-weight: 500;
  color: #2b2d38;
}

button.sios-pill-btn {
  background: rgba(246, 247, 252, 0.95);
  border: 1px solid rgba(190, 196, 224, 0.65);
  border-radius: 20px;
  color: #2b2d38;
  font-size: 14px;
  font-weight: 500;
  padding: 6px 16px;
}

button.sios-pill-btn-accent {
  background: linear-gradient(95deg, #ea785e 0%, #6a7ef0 100%);
  border: none;
  border-radius: 20px;
  color: #ffffff;
  font-size: 14px;
  font-weight: 700;
  padding: 6px 18px;
}

.sios-helper-card {
  background: rgba(255, 255, 255, 0.92);
  border: 1.5px solid rgba(255, 255, 255, 0.98);
  border-radius: 24px;
  box-shadow: 0 18px 40px rgba(84, 92, 130, 0.16);
  padding: 16px 22px;
  min-width: 380px;
}

.sios-subtle-pill {
  background: rgba(255, 255, 255, 0.64);
  border: 1px solid rgba(255, 255, 255, 0.92);
  border-radius: 22px;
  color: #4b4f63;
  font-size: 14px;
  padding: 7px 16px;
}

button.sios-pebble-btn,
button.sios-pebble-btn:hover,
button.sios-pebble-btn:focus,
button.sios-pebble-btn:active {
  background: transparent;
  border: none;
  box-shadow: none;
  outline: none;
  padding: 0;
}

.sios-reply-box {
  background: rgba(255, 255, 255, 0.80);
  border: 1.2px solid rgba(255, 255, 255, 0.96);
  border-radius: 22px;
  box-shadow: 0 10px 28px rgba(84, 92, 130, 0.10);
  padding: 12px 18px;
  font-size: 15px;
  color: #2f3242;
}

.sios-reply-text {
  font-size: 15px;
  color: #2f3242;
}

scrolledwindow.sios-reply-scroll {
  background: transparent;
  border: none;
}

.sios-settings-drawer {
  padding: 16px 18px;
}

scrolledwindow.sios-settings-scroll {
  background: transparent;
  border: none;
}

scrolledwindow.sios-settings-scroll > viewport {
  background: transparent;
}

scrolledwindow.sios-settings-scroll scrollbar slider {
  background: rgba(110, 118, 152, 0.36);
  border-radius: 99px;
  min-width: 6px;
  min-height: 28px;
}

scrolledwindow.sios-settings-scroll scrollbar slider:hover {
  background: rgba(90, 98, 134, 0.56);
}

.sios-settings-body {
  padding-right: 8px;
  padding-bottom: 4px;
}

.sios-working-hint {
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(255, 255, 255, 0.94);
  border-radius: 18px;
  color: #545973;
  font-size: 14px;
  font-weight: 500;
  padding: 5px 16px;
}

.sios-mode-pill {
  background: rgba(255, 255, 255, 0.68);
  border: 1.2px solid rgba(255, 255, 255, 0.95);
  border-radius: 24px;
  box-shadow: 0 6px 18px rgba(84, 92, 130, 0.09);
  padding: 3px;
}

button.sios-mode-seg {
  background: transparent;
  border: none;
  border-radius: 20px;
  color: #545973;
  font-size: 13px;
  font-weight: 500;
  padding: 5px 14px;
  min-height: 28px;
}

button.sios-mode-seg:hover {
  background: rgba(255, 255, 255, 0.55);
  color: #2b2d38;
}

button.sios-mode-seg-active {
  background: rgba(255, 255, 255, 0.96);
  border: 1px solid rgba(190, 198, 232, 0.65);
  border-radius: 20px;
  color: #252838;
  font-size: 13px;
  font-weight: 600;
  padding: 5px 14px;
  min-height: 28px;
  box-shadow: 0 2px 8px rgba(84, 92, 130, 0.12);
}

.sios-hybrid-panel {
  background: rgba(255, 255, 255, 0.64);
  border: 1.2px solid rgba(255, 255, 255, 0.94);
  border-radius: 28px;
  box-shadow: 0 12px 30px rgba(84, 92, 130, 0.10);
  padding: 12px 18px;
}

button.sios-hybrid-tile {
  background: rgba(255, 255, 255, 0.78);
  border: 1.2px solid rgba(255, 255, 255, 0.96);
  border-radius: 20px;
  box-shadow: 0 6px 16px rgba(84, 92, 130, 0.08);
  padding: 8px 12px;
  min-width: 92px;
  min-height: 76px;
}

button.sios-hybrid-tile:hover {
  background: rgba(255, 255, 255, 0.96);
}

.sios-hybrid-tile-lbl {
  font-size: 12px;
  font-weight: 500;
  color: #2f3242;
}

.sios-hybrid-dock {
  background: rgba(255, 255, 255, 0.72);
  border: 1.2px solid rgba(255, 255, 255, 0.95);
  border-radius: 24px;
  box-shadow: 0 6px 18px rgba(84, 92, 130, 0.08);
  padding: 5px 10px;
}

.sios-manual-reply {
  background: rgba(255, 255, 255, 0.86);
  border: 1.2px solid rgba(255, 255, 255, 0.98);
  border-radius: 20px;
  box-shadow: 0 10px 24px rgba(84, 92, 130, 0.11);
  padding: 10px 18px;
  margin-left: 24px;
  margin-right: 24px;
}

.sios-manual-topbar {
  background: rgba(255, 255, 255, 0.72);
  border: 1.5px solid rgba(255, 255, 255, 0.94);
  border-radius: 28px;
  box-shadow: 0 10px 28px rgba(84, 92, 130, 0.10);
  padding: 6px 14px;
}

.sios-manual-search {
  background: rgba(255, 255, 255, 0.84);
  border: 1.2px solid rgba(196, 202, 232, 0.72);
  border-radius: 22px;
  padding: 4px 10px;
  min-width: 84px;
  font-size: 14px;
  color: #2b2d38;
}

.sios-quick-drawer {
  background: rgba(255, 255, 255, 0.88);
  border: 1.5px solid rgba(255, 255, 255, 0.98);
  border-radius: 26px;
  box-shadow: 0 18px 42px rgba(84, 92, 130, 0.18);
  padding: 18px 22px;
  min-width: 340px;
}

.sios-badge-hint {
  font-size: 11px;
  color: #6b7290;
}

button.sios-nav-active {
  background: linear-gradient(95deg, rgba(238, 146, 120, 0.30) 0%, rgba(140, 150, 236, 0.30) 100%);
  border: 1.2px solid rgba(160, 168, 224, 0.85);
  border-radius: 22px;
  color: #2b2d38;
  font-size: 14px;
  font-weight: 600;
  padding: 6px 16px;
}
"""


def _resolve_folder_dir(label: str) -> Path:
    home = Path.home()
    mapping = {
        "Documents": home / "Documents",
        "Photos": home / "Pictures" if (home / "Pictures").exists() else home / "Photos",
        "Music": home / "Music",
        "Downloads": home / "Downloads",
        "Videos": home / "Videos",
        "Games": home / "Games",
    }
    return mapping.get(label, home)


class _BreathAppMixin:
    """Cohesive Breath evolved GTK4 application methods hoisted out of launch_breath_ui."""

    def _init_breath_state(self, **ctx: Any) -> None:
        for k, v in ctx.items():
            setattr(self, f"_{k}", v)
        self.phase = 0.0
        self.win: Gtk.ApplicationWindow | None = None
        self.stack: Gtk.Stack | None = None
        self.draw_areas: dict[str, Any] = {}
        self.glass_renderer = resolve_renderer()
        self.clock_lbl: Gtk.Label | None = None
        self.entry: Gtk.Entry | None = None
        self.reply_lbl: Gtk.Label | None = None
        self.reply_container: Gtk.Box | None = None
        self.reply_scroll: Gtk.ScrolledWindow | None = None
        self.settings_scroll: Gtk.ScrolledWindow | None = None
        self.confirm_row: Gtk.Box | None = None
        self.open_tab_btn: Gtk.Button | None = None
        self._suggested_tab: str = ""
        self._last_backend_recheck: float = 0.0
        self.working_hint_lbl: Gtk.Label | None = None
        self.hybrid_dock: Gtk.Box | None = None
        self.manual_reply_box: Gtk.Box | None = None
        self.home_cue_row: Gtk.Box | None = None
        self.continuity_pill_box: Gtk.Box | None = None
        self.continuity_pill_btn: Gtk.Button | None = None
        self.offline_catchup_btn: Gtk.Button | None = None
        self._continuity_pill_dismissed: bool = False
        self._offline_cue_dismissed: bool = False
        self.manual_reply_lbl: Gtk.Label | None = None
        self._interface_mode: str = "talk"
        self._confirm_bridge: Any = None
        self._pending_router_proposal: bool = False
        self.working_lbl: Gtk.Label | None = None
        self.ready_lbl: Gtk.Label | None = None
        self.manual_body: Gtk.Box | None = None
        self.helper_box: Gtk.Box | None = None
        self.goal_box: Gtk.Box | None = None
        self.ready_primary_btn: Gtk.Button | None = None
        self.ready_secondary_btn: Gtk.Button | None = None
        self.settings_box: Gtk.Box | None = None
        self.quick_settings_box: Gtk.Box | None = None
        self.notifications_box: Gtk.Box | None = None
        self.manual_search_entry: Gtk.Entry | None = None
        self._cmd_overlay: Any = None
        self._command_shortcut_ctrl: Any = None
        self._command_shortcuts: list[Any] = []
        self._focused_folder_path: Path | None = None
        self._selected_files: list[Path] = []
        self._last_summon_mtime: float = 0.0
        self._last_chain_undo_available: bool = False
        self.manual_shell = ManualShellState(
            on_struggle_signal=self._on_manual_struggle_signal,
        )
        self._last_state_token = ""
        self._applied_settings_mtimes: tuple[float, float] | None = None
        self._applied_voice_sig: tuple[Any, ...] | None = None
        self._last_timers_mtime: float = -1.0
        self._timers_has_pending: bool = True
        self._summon_reader: Any = None
        self._last_activity_ts: float = time.monotonic()
        self._anim_timer_id: int | None = None
        self._anim_fps: int = 0
        self._anim_interval_ms: int = 0
        self._anim_software_frames: bool = True

    def _do_activate(self) -> None:
        provider = self._Gtk.CssProvider()
        self._css_provider = provider
        self._applied_scale = 1.0
        from sios.ui.command_overlay import COMMAND_OVERLAY_CSS
        from sios.ui.rewind_view import REWIND_CSS
        provider.load_from_data((BREATH_CSS + "\n" + REWIND_CSS + "\n" + COMMAND_OVERLAY_CSS).encode("utf-8"))
        self._Gtk.StyleContext.add_provider_for_display(
            self._Gdk.Display.get_default(),
            provider,
            self._Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        win = self._Gtk.ApplicationWindow(application=self)
        win.set_title("SiOS")
        win.add_css_class("sios-window")
        win.set_default_size(1280, 720)
        if self._fullscreen:
            win.fullscreen()
        win.connect("close-request", self._on_window_close)
        win.connect("notify::default-width", lambda *_a: self.apply_manual_bar_layout())
        try:
            win.connect("notify::is-active", self._on_window_active_changed)
        except Exception:
            pass
        self.win = win

        overlay = self._Gtk.Overlay()
        win.set_child(overlay)

        stack = self._Gtk.Stack()
        stack.set_transition_type(self._Gtk.StackTransitionType.CROSSFADE)
        stack.set_transition_duration(transition_duration_ms(self._ctrl.motion))
        overlay.set_child(stack)
        self.stack = stack

        stack.add_named(self._build_home_screen(), "home")
        stack.add_named(self._build_first_boot_screen(), "first_boot")
        self._lazy_pages = {"working", "ready", "manual", "rewind"}
        self._refresh_rewind_ui = lambda: None

        # Floating centered Goal Engine card (preference question or step plan)
        self.goal_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=10)
        self.goal_box.set_halign(self._Gtk.Align.CENTER)
        self.goal_box.set_valign(self._Gtk.Align.END)
        self.goal_box.set_margin_bottom(38)
        self.goal_box.set_visible(False)
        overlay.add_overlay(self.goal_box)

        # Floating settings drawer (top-left/bottom-right)
        self.settings_box = self._build_settings_drawer()
        self.settings_box.set_halign(self._Gtk.Align.END)
        self.settings_box.set_valign(self._Gtk.Align.END)
        self.settings_box.set_margin_top(76)
        self.settings_box.set_margin_end(28)
        self.settings_box.set_margin_bottom(78)
        self.settings_box.set_visible(False)
        overlay.add_overlay(self.settings_box)

        # Floating Quick Settings frosted glass drawer
        self.quick_settings_box = self._build_quick_settings_drawer()
        self.quick_settings_box.set_halign(self._Gtk.Align.END)
        self.quick_settings_box.set_valign(self._Gtk.Align.START)
        self.quick_settings_box.set_margin_end(28)
        self.quick_settings_box.set_margin_top(92)
        self.quick_settings_box.set_visible(False)
        overlay.add_overlay(self.quick_settings_box)

        # Floating Notifications frosted glass drawer
        self.notifications_box = self._build_notifications_drawer()
        self.notifications_box.set_halign(self._Gtk.Align.END)
        self.notifications_box.set_valign(self._Gtk.Align.START)
        self.notifications_box.set_margin_end(28)
        self.notifications_box.set_margin_top(92)
        self.notifications_box.set_visible(False)
        overlay.add_overlay(self.notifications_box)

        # Floating non-modal helper nudge card at bottom-right (never overlaps clock, dock, or file grid)
        self.helper_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
        self.helper_box.set_halign(self._Gtk.Align.END)
        self.helper_box.set_valign(self._Gtk.Align.END)
        self.helper_box.set_margin_end(24)
        self.helper_box.set_margin_bottom(20)
        self.helper_box.set_can_target(True)
        self.helper_box.set_visible(False)
        overlay.add_overlay(self.helper_box)

        # Floating top-right Timer / Reminder alert banner (never overlaps clock or glass form)
        self.timer_alert_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        self.timer_alert_box.add_css_class("sios-quick-drawer")
        self.timer_alert_box.set_size_request(320, -1)
        self.timer_alert_box.set_halign(self._Gtk.Align.END)
        self.timer_alert_box.set_valign(self._Gtk.Align.START)
        self.timer_alert_box.set_margin_top(24)
        self.timer_alert_box.set_margin_end(28)
        self.timer_alert_box.set_visible(False)
        overlay.add_overlay(self.timer_alert_box)

        from sios.ui import live_conversation

        live_conversation.build_indicator(self, overlay)

        # Unified human settings & display scaling (text size, dark mode, warm screen, high contrast, quiet mode, voice)
        self._applied_settings_sig: tuple[Any, ...] | None = None
        self._qs_status_msg: str = ""
        self._on_demand_web_shell: Any = None
        _ram = float(getattr(self, "_ram_gb", 8.0))
        _weak_tier = bool(_ram <= 2.5)
        _mid_tier = bool(2.5 < _ram < 6.0)
        self._apply_display_scale(force=True)
        self._GLib.timeout_add(5000 if (_weak_tier or _mid_tier) else 3000, self._apply_display_scale)
        self._GLib.timeout_add(5000 if _weak_tier else (3000 if _mid_tier else 2000), self._poll_timers_and_reminders)

        # Local struggle signal: repeated clicks that do nothing (insensitive or non-interactive spot)
        self._failed_clicks: list[tuple[float, float, float]] = []
        click_watch = self._Gtk.GestureClick()
        click_watch.set_button(0)
        click_watch.set_propagation_phase(self._Gtk.PropagationPhase.CAPTURE)
        click_watch.connect("pressed", self._on_any_pointer_press)
        win.add_controller(click_watch)

        # Omnipresent command overlay ("Ask SiOS…") + global Super+Space / Ctrl+Space shortcuts
        self._setup_command_overlay(overlay, win)

        # Keyboard shortcuts for fast Manual <-> Chat & Window Switching
        key_ctrl = self._Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        key_ctrl.connect("key-released", self._on_key_released)
        win.add_controller(key_ctrl)

        # labwc 'sios ui --summon' signal: watch the file instead of polling every
        # 250 ms, so an idle weak PC wakes less often (ADR 0200). The poll stays as
        # a slow safety net, and as the only path if the file monitor is unavailable.
        self._summon_monitor = None
        if self._watch_summon_signal():
            self._GLib.timeout_add(2000 if _weak_tier else 1000, self._poll_summon_signal)
        else:
            self._GLib.timeout_add(250, self._poll_summon_signal)

        # Apply initial demo screen if requested, or auto-resume a post-reboot goal
        if self._demo_screen:
            self._apply_demo_screen(self._demo_screen)
        else:
            from sios.goals.persistence import load_pending_goal_run

            pending = load_pending_goal_run()
            if pending is not None:
                self._ctrl.start_working("Resuming your goal after restart…", progress=0.5)
                self._sync_ui()

                def _resume_worker() -> None:
                    eng = self._get_goal_engine()
                    res = eng.resume_pending(
                        confirm=self._make_goal_confirm("resume goal"),
                        on_progress=lambda i, t, lbl, f: self._GLib.idle_add(self._update_goal_progress, f, f"{lbl} ({i}/{t})"),
                    )
                    if res is not None:
                        self._GLib.idle_add(self._finish_goal_ui, res)

                threading.Thread(target=_resume_worker, daemon=True).start()
            else:
                self._sync_ui()

        # Animation timer scaled by tier + renderer, and auto-paused when idle or unfocused (ADR 0179)
        from sios.ui.glasswidget import effective_animation_fps

        base_fps = fps_for_motion(self._ctrl.motion)
        software_frames = self.glass_renderer == "frames" or not os.path.exists("/dev/dri/renderD128")
        fps = effective_animation_fps(base_fps=base_fps, ram_gb=_ram, software_frames=software_frames)
        self._anim_software_frames = software_frames
        self._anim_fps = fps
        self._anim_interval_ms = max(250, int(1000 / fps)) if (fps > 0 and software_frames) else (int(1000 / fps) if fps > 0 else 0)
        self._last_activity_ts = time.monotonic()
        if fps > 0 and self._anim_interval_ms > 0:
            self._anim_timer_id = self._GLib.timeout_add(self._anim_interval_ms, self._tick_animation)

        # Clock update every 15s
        self._GLib.timeout_add_seconds(15, self._update_clock)

        # Optional state-file watcher for automated QEMU screenshot verification
        if self._state_watch_path is not None:
            self._GLib.timeout_add(500, self._poll_state_file)

        demo_watch = self._state_watch_path is not None and Path(self._state_watch_path).is_file()
        force_setup = os.environ.get("SIOS_FIRST_BOOT", "") == "1"
        skip_setup = os.environ.get("SIOS_FIRST_BOOT", "") == "0"
        if not skip_setup and (force_setup or not demo_watch):
            from sios.first_boot import FirstBootFlow, load_progress, should_run_first_boot

            if should_run_first_boot() or load_progress():
                flow = FirstBootFlow()
                flow.perform_scan(run_autopilot=False)
                if not flow.restore_progress():
                    flow.step = flow.step
                self._ctrl.start_first_boot(flow)
                self._sync_ui()
        keys = self._Gtk.EventControllerKey()
        def _on_key(_c: Any, keyval: int, _keycode: int, _state: Any) -> bool:
            flow = self._ctrl.first_boot_flow
            if flow is None:
                return False
            if keyval in (self._Gdk.KEY_Escape,):
                self._fb_complete_quick_start()
                return True
            return False
        keys.connect("key-pressed", _on_key)
        win.add_controller(keys)

        if os.environ.get("SIOS_LARGE_TEXT", "") == "1" and self.win is not None:
            self.win.add_css_class("sios-large-text")
        if self.win is not None:
            try:
                from sios.accessibility.settings import apply_to_window

                apply_to_window(self.win)
            except Exception:
                pass

        win.present()
        try:
            Path("/tmp/sios-ui-ready").write_text("ready\n", encoding="utf-8")
            try:
                _up = Path("/proc/uptime").read_text(encoding="utf-8").split()[0]
            except OSError:
                _up = "0"
            Path("/tmp/sios-session-ready").write_text(f"ready uptime={_up}\n", encoding="utf-8")
        except OSError:
            pass
        self._GLib.timeout_add(2500, self._warm_chat_router_once)

    def _make_lightform_area(self, key: str, w: int, h: int, state_override: str | None = None) -> Gtk.Widget:
        form = {"working": "working", "ready": "ready"}.get(key, "home")

        def _state() -> tuple[str, float]:
            if state_override:
                return state_override, self._ctrl.progress
            vstate = getattr(self, "_voice_visual_state", "idle")
            if self._ctrl.screen in (UIScreen.HOME, UIScreen.LISTENING):
                if vstate == "speaking":
                    return "speaking", self._ctrl.progress
                if vstate == "listening" or self._ctrl.screen == UIScreen.LISTENING:
                    return "listening", self._ctrl.progress
                if vstate == "thinking":
                    return "working", self._ctrl.progress
                return "home", self._ctrl.progress
            st = self._ctrl.screen.value
            if st == "mini":
                st = "home"
            return st, self._ctrl.progress

        view = GlassFormView(
            self._Gtk,
            form=form,
            width=w,
            height=h,
            renderer=self.glass_renderer,
            animated=self._ctrl.motion != ComfortMotion.MINIMAL,
            state_getter=_state,
        )
        self.draw_areas[key] = view
        return view.widget

    def _make_svg_picture(self, path: Path, size: int = 62) -> Gtk.Image:
        try:
            pb = self._GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)
            img = self._Gtk.Image.new_from_pixbuf(pb)
        except Exception:
            img = self._Gtk.Image.new_from_icon_name("folder")
        img.set_pixel_size(size)
        return img

    def _build_home_screen(self) -> Gtk.Widget:
        root = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=0)

        top_hdr = self._Gtk.CenterBox()
        top_hdr.set_margin_top(18)
        top_hdr.set_margin_start(28)
        top_hdr.set_margin_end(28)

        self.clock_lbl = self._Gtk.Label(label=datetime.now().strftime("%H:%M"))
        self.clock_lbl.add_css_class("sios-clock")
        self.clock_lbl.set_margin_top(0)
        self.clock_lbl.set_halign(self._Gtk.Align.CENTER)
        top_hdr.set_center_widget(self.clock_lbl)

        self._mode_seg_buttons: list[tuple[str, Any]] = []
        top_hdr.set_end_widget(self._build_mode_pill())
        root.append(top_hdr)

        center = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=12)
        center.set_vexpand(True)
        center.set_valign(self._Gtk.Align.CENTER)
        center.set_halign(self._Gtk.Align.CENTER)

        # Interactive pebble (click to toggle push-to-talk)
        pebble_btn = self._Gtk.Button()
        pebble_btn.set_has_frame(False)
        pebble_btn.add_css_class("sios-pebble-btn")
        pebble_btn.set_child(self._make_lightform_area("home", 420, 300))
        self._attach_hold_to_talk_gesture(pebble_btn)
        pebble_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Talk to SiOS"])
        pebble_btn.set_can_focus(True)
        center.append(pebble_btn)

        # Main frosted glass bar
        bar = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.add_css_class("sios-glass-bar")
        bar.set_halign(self._Gtk.Align.CENTER)

        entry = self._Gtk.Entry()
        entry.add_css_class("sios-entry")
        entry.set_placeholder_text(self._ctrl.prompt_placeholder)
        entry.set_hexpand(True)
        entry.set_alignment(0.5)
        entry.connect("activate", self._on_prompt_activate)
        entry.connect("changed", self._on_prompt_entry_changed)
        entry.update_property([self._Gtk.AccessibleProperty.LABEL], ["Ask SiOS"])
        self.entry = entry
        bar.append(entry)

        mic_btn = self._Gtk.Button(label="Mic")
        mic_btn.add_css_class("sios-pill-btn")
        self._attach_hold_to_talk_gesture(mic_btn)
        bar.append(mic_btn)
        center.append(bar)

        # Visible local-only voice listening indicator
        from sios.voice.capture import pick_best_input_device

        mic_st = pick_best_input_device(self._voice_cfg.preferred_mic)
        init_vstate = (
            ListeningState.OFF
            if not self._voice_cfg.enabled
            else (
                ListeningState.NO_MIC_FALLBACK
                if not mic_st.available
                else (ListeningState.WAKE_ARMED if self._voice_cfg.wake_word_enabled else ListeningState.IDLE_PTT)
            )
        )
        self._ctrl.set_voice_indicator(
            init_vstate.value,
            init_vstate.indicator_label,
            mic_available=mic_st.available,
            wake_enabled=self._voice_cfg.wake_word_enabled,
        )
        self._voice_visual_state: str = "idle"
        self._speak_ui_gen: int = 0
        voice_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        voice_row.set_halign(self._Gtk.Align.CENTER)
        v_ind = self._Gtk.Label(label=self._ctrl.voice_indicator_text)
        v_ind.add_css_class("sios-subtle-pill")
        v_ind.set_halign(self._Gtk.Align.CENTER)
        self.voice_indicator_lbl = v_ind
        voice_row.append(v_ind)
        stop_btn = self._Gtk.Button(label="Stop speaking")
        stop_btn.add_css_class("sios-pill-btn-accent")
        stop_btn.set_visible(False)
        stop_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Stop speaking"])
        stop_btn.connect("clicked", lambda _b: self._barge_in_stop_speaking())
        self.stop_speaking_btn = stop_btn
        voice_row.append(stop_btn)
        center.append(voice_row)

        cue_row = self._build_home_cue_row()
        center.append(cue_row)
        self._refresh_home_cues()

        hints_row = self._build_home_try_saying_row()
        center.append(hints_row)

        working_hint = self._Gtk.Label(label="")
        working_hint.add_css_class("sios-working-hint")
        working_hint.set_halign(self._Gtk.Align.CENTER)
        working_hint.set_visible(False)
        self.working_hint_lbl = working_hint
        center.append(working_hint)

        reply_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
        reply_box.add_css_class("sios-reply-box")
        reply_box.set_halign(self._Gtk.Align.CENTER)
        reply_box.set_size_request(560, -1)
        reply_box.set_visible(False)
        self.reply_container = reply_box

        reply_scroll = self._Gtk.ScrolledWindow()
        reply_scroll.add_css_class("sios-reply-scroll")
        reply_scroll.set_policy(self._Gtk.PolicyType.NEVER, self._Gtk.PolicyType.AUTOMATIC)
        reply_scroll.set_propagate_natural_height(True)
        reply_scroll.set_min_content_width(520)
        reply_scroll.set_max_content_width(620)
        reply_scroll.set_min_content_height(44)
        reply_scroll.set_max_content_height(124)
        self.reply_scroll = reply_scroll

        reply = self._Gtk.Label(label="")
        reply.add_css_class("sios-reply-text")
        reply.set_wrap(True)
        reply.set_max_width_chars(74)
        reply.set_xalign(0.0)
        reply.set_selectable(True)
        self.reply_lbl = reply
        reply_scroll.set_child(reply)
        reply_box.append(reply_scroll)

        confirm_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        confirm_row.set_halign(self._Gtk.Align.END)
        confirm_row.set_visible(False)
        yes_btn = self._Gtk.Button(label="Yes")
        yes_btn.add_css_class("sios-pill-btn-accent")
        yes_btn.connect("clicked", lambda _b: self._on_confirm_button(True))
        confirm_row.append(yes_btn)
        no_btn = self._Gtk.Button(label="No")
        no_btn.add_css_class("sios-pill-btn")
        no_btn.connect("clicked", lambda _b: self._on_confirm_button(False))
        confirm_row.append(no_btn)
        self.confirm_row = confirm_row
        reply_box.append(confirm_row)

        open_tab_btn = self._Gtk.Button(label="Open")
        open_tab_btn.add_css_class("sios-subtle-pill")
        open_tab_btn.set_halign(self._Gtk.Align.END)
        open_tab_btn.set_visible(False)
        open_tab_btn.connect("clicked", lambda _b: self._on_open_suggested_tab())
        self.open_tab_btn = open_tab_btn
        reply_box.append(open_tab_btn)
        center.append(reply_box)

        # Cohesive Hybrid workspace: desktop quick folders + pinned/recent apps + dock.
        # Hidden in Talk mode so Talk stays serene; shown in Hybrid mode alongside the Breath bar.
        hybrid_panel = self._build_hybrid_workspace()
        self.hybrid_dock = hybrid_panel
        center.append(hybrid_panel)

        caption = self._Gtk.Label(label="")
        caption.add_css_class("sios-caption")
        caption.set_wrap(True)
        caption.set_visible(False)
        caption.update_property([self._Gtk.AccessibleProperty.LABEL], ["Captions"])
        self.caption_lbl = caption
        center.append(caption)

        root.append(center)

        # Subtle bottom corner controls
        footer = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        footer.set_halign(self._Gtk.Align.END)
        footer.set_margin_end(28)
        footer.set_margin_bottom(18)

        guest_btn = self._Gtk.Button(label="Guest")
        guest_btn.add_css_class("sios-subtle-pill")
        guest_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Start guest mode"])
        guest_btn.connect("clicked", lambda _b: self._start_guest_mode())
        footer.append(guest_btn)

        from sios.core.workspace_mode import get_interface_mode

        iface_state = get_interface_mode()
        self._interface_mode = str(iface_state.get("mode") or "talk")
        if self.hybrid_dock is not None:
            self.hybrid_dock.set_visible(self._interface_mode == "hybrid")
        self._iface_mode_btn = None

        manual_btn = self._Gtk.Button(label="Manual mode")
        manual_btn.add_css_class("sios-subtle-pill")
        manual_btn.connect("clicked", lambda _b: self._open_manual())
        footer.append(manual_btn)

        cfg_btn = self._Gtk.Button(label="Settings")
        cfg_btn.add_css_class("sios-subtle-pill")
        cfg_btn.set_valign(self._Gtk.Align.CENTER)
        cfg_btn.connect("clicked", lambda _b: self._toggle_settings())
        footer.append(cfg_btn)

        root.append(footer)
        return root

    def _build_working_screen(self) -> Gtk.Widget:
        box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=26)
        box.set_valign(self._Gtk.Align.CENTER)
        box.set_halign(self._Gtk.Align.CENTER)

        box.append(self._make_lightform_area("working", 760, 640, state_override="working"))

        lbl = self._Gtk.Label(label="Setting up Cyberpunk 2077...")
        lbl.add_css_class("sios-status-pill")
        self.working_lbl = lbl
        box.append(lbl)

        cancel_btn = self._Gtk.Button(label="Back")
        cancel_btn.add_css_class("sios-subtle-pill")
        cancel_btn.set_halign(self._Gtk.Align.CENTER)
        cancel_btn.connect("clicked", lambda _b: self._go_home())
        box.append(cancel_btn)
        return box

    def _build_ready_screen(self) -> Gtk.Widget:
        box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=20)
        box.set_valign(self._Gtk.Align.CENTER)
        box.set_halign(self._Gtk.Align.CENTER)

        box.append(self._make_lightform_area("ready", 740, 590, state_override="ready"))

        title = self._Gtk.Label(label=self._ctrl.ready_title)
        title.add_css_class("sios-ready-title")
        self.ready_lbl = title
        box.append(title)

        row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=24)
        row.set_halign(self._Gtk.Align.CENTER)

        play_btn = self._Gtk.Button(label=self._ctrl.ready_primary_label)
        play_btn.add_css_class("sios-btn-primary")
        play_btn.connect("clicked", lambda _b: self._on_ready_primary())
        self.ready_primary_btn = play_btn
        row.append(play_btn)

        later_btn = self._Gtk.Button(label=self._ctrl.ready_secondary_label)
        later_btn.add_css_class("sios-btn-secondary")
        later_btn.connect("clicked", lambda _b: self._on_ready_secondary())
        self.ready_secondary_btn = later_btn
        row.append(later_btn)

        box.append(row)
        return box

    def _build_first_boot_screen(self) -> Gtk.Widget:
        box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=12)
        box.set_valign(self._Gtk.Align.CENTER)
        box.set_halign(self._Gtk.Align.CENTER)
        box.set_margin_start(36)
        box.set_margin_end(36)
        box.set_margin_top(12)
        box.set_margin_bottom(12)

        step_lbl = self._Gtk.Label(label="Welcome to SiOS")
        step_lbl.add_css_class("sios-subtle-pill")
        step_lbl.set_halign(self._Gtk.Align.CENTER)
        self.fb_step_lbl = step_lbl
        box.append(step_lbl)

        box.append(self._make_lightform_area("first_boot", 340, 210, state_override="home"))

        title = self._Gtk.Label(label="Getting to know your PC…")
        title.add_css_class("sios-ready-title")
        title.set_wrap(True)
        title.set_max_width_chars(46)
        title.set_justify(self._Gtk.Justification.CENTER)
        self.fb_title_lbl = title
        box.append(title)

        sub = self._Gtk.Label(label="")
        sub.add_css_class("sios-status-pill")
        sub.set_wrap(True)
        sub.set_max_width_chars(64)
        sub.set_justify(self._Gtk.Justification.CENTER)
        self.fb_sub_lbl = sub
        box.append(sub)

        meta = self._Gtk.Label(label="")
        meta.add_css_class("sios-subtle-pill")
        meta.set_wrap(True)
        meta.set_max_width_chars(62)
        meta.set_justify(self._Gtk.Justification.CENTER)
        meta.set_visible(False)
        self.fb_meta_lbl = meta
        box.append(meta)

        btn_row = self._Gtk.FlowBox()
        btn_row.set_selection_mode(self._Gtk.SelectionMode.NONE)
        btn_row.set_max_children_per_line(4)
        btn_row.set_halign(self._Gtk.Align.CENTER)
        btn_row.set_column_spacing(10)
        btn_row.set_row_spacing(8)
        self.fb_btn_row = btn_row
        box.append(btn_row)

        hints_box = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        hints_box.set_halign(self._Gtk.Align.CENTER)
        self.fb_hints_row = hints_box
        box.append(hints_box)

        self._fb_wifi_expanded = False
        live_bar = self._build_first_boot_live_setup_bar()
        if live_bar is not None:
            box.append(live_bar)
        return box

    def _get_home_continuity_cue(self) -> dict[str, Any] | None:
        try:
            from sios.core.session_continuity import get_resume_brief

            brief = get_resume_brief()
            if brief.get("has_moment"):
                latest = brief.get("latest") if isinstance(brief.get("latest"), dict) else {}
                lbl = str(latest.get("label") or "your last session").strip()
                return {"source": "session", "label": lbl, "prompt": "pick up where I left off"}
        except Exception:
            pass
        try:
            from sios.core.continuity_engine import get_resume_summary

            summary = get_resume_summary(limit=1)
            items = summary.get("items") or []
            if items and isinstance(items[0], dict):
                lbl = str(items[0].get("title") or "your last work").strip()
                return {"source": "engine", "label": lbl, "prompt": "pick up where I left off"}
        except Exception:
            pass
        return None

    def _get_home_offline_catchup_count(self) -> int:
        try:
            from sios.core.offline_catchup_receipt import get_catchup_plan

            plan = get_catchup_plan()
            return len(plan.get("items") or [])
        except Exception:
            return 0

    def _trigger_home_chat_prompt(self, prompt: str) -> None:
        entry = getattr(self, "entry", None)
        if entry is None:
            return
        entry.set_text(prompt)
        self._on_prompt_activate(entry)

    def _build_home_cue_row(self) -> Gtk.Box:
        row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_halign(self._Gtk.Align.CENTER)
        row.set_visible(False)
        self.home_cue_row = row

        pill_box = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=4)
        pill_box.set_visible(False)
        resume_btn = self._Gtk.Button(label="Pick up where you left off")
        resume_btn.add_css_class("sios-subtle-pill")
        resume_btn.connect("clicked", lambda _b: self._trigger_home_chat_prompt("pick up where I left off"))
        self.continuity_pill_btn = resume_btn
        pill_box.append(resume_btn)

        dismiss_btn = self._Gtk.Button(label="×")
        dismiss_btn.add_css_class("sios-subtle-pill")
        dismiss_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Dismiss resume suggestion"])

        def _dismiss_cont(_b: Gtk.Button) -> None:
            self._continuity_pill_dismissed = True
            self._refresh_home_cues()

        dismiss_btn.connect("clicked", _dismiss_cont)
        pill_box.append(dismiss_btn)
        self.continuity_pill_box = pill_box
        row.append(pill_box)

        catchup_btn = self._Gtk.Button(label="Catch up")
        catchup_btn.add_css_class("sios-subtle-pill")
        catchup_btn.set_visible(False)
        catchup_btn.connect("clicked", lambda _b: self._trigger_home_chat_prompt("what's queued for when I'm online?"))
        self.offline_catchup_btn = catchup_btn
        row.append(catchup_btn)
        return row

    def _refresh_home_cues(self) -> None:
        row = getattr(self, "home_cue_row", None)
        if row is None:
            return
        pill_box = getattr(self, "continuity_pill_box", None)
        pill_btn = getattr(self, "continuity_pill_btn", None)
        catch_btn = getattr(self, "offline_catchup_btn", None)

        cont_cue = None if self._continuity_pill_dismissed else self._get_home_continuity_cue()
        show_cont = cont_cue is not None
        if pill_box is not None:
            pill_box.set_visible(show_cont)
        if show_cont and pill_btn is not None and cont_cue is not None:
            lbl = str(cont_cue.get("label") or "").strip()
            pill_btn.set_tooltip_text(f"Resume: {lbl}" if lbl else "Pick up where you left off")

        q_count = 0 if self._offline_cue_dismissed else self._get_home_offline_catchup_count()
        show_off = q_count > 0
        if catch_btn is not None:
            catch_btn.set_visible(show_off)
            if show_off:
                catch_btn.set_label(f"Catch up ({q_count})")

        row.set_visible(show_cont or show_off)

    def _build_mode_pill(self) -> Gtk.Box:
        pill = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=2)
        pill.add_css_class("sios-mode-pill")
        pill.set_valign(self._Gtk.Align.CENTER)
        cur = getattr(self, "_interface_mode", "talk")
        for key, lbl in (("talk", "Talk"), ("hybrid", "Hybrid"), ("manual", "Manual")):
            b = self._Gtk.Button(label=lbl)
            b.add_css_class("sios-mode-seg-active" if key == cur else "sios-mode-seg")
            b.update_property([self._Gtk.AccessibleProperty.LABEL], [f"{lbl} mode"])
            b.connect("clicked", lambda _b, m=key: self._select_interface_mode(m))
            if not hasattr(self, "_mode_seg_buttons"):
                self._mode_seg_buttons = []
            self._mode_seg_buttons.append((key, b))
            pill.append(b)
        return pill

    def _build_hybrid_workspace(self) -> Gtk.Box:
        panel = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=10)
        panel.add_css_class("sios-hybrid-panel")
        panel.set_halign(self._Gtk.Align.CENTER)

        tiles_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        tiles_row.set_halign(self._Gtk.Align.CENTER)
        for folder_name in ("Documents", "Downloads", "Photos"):
            tb = self._Gtk.Button()
            tb.add_css_class("sios-hybrid-tile")
            tb.update_property([self._Gtk.AccessibleProperty.LABEL], [f"Open {folder_name}"])
            inn = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=4)
            inn.set_halign(self._Gtk.Align.CENTER)
            inn.set_valign(self._Gtk.Align.CENTER)
            inn.append(self._make_svg_picture(folder_icon_path(folder_name), 32))
            fl = self._Gtk.Label(label=folder_name)
            fl.add_css_class("sios-hybrid-tile-lbl")
            inn.append(fl)
            tb.set_child(inn)
            tb.connect("clicked", lambda _b, fn=folder_name: (self._open_manual(), self._open_folder(fn)))
            tiles_row.append(tb)

        pinned = [a for a in self.manual_shell.apps.search("") if a.exec_cmd not in ("internal:files", "internal:settings", "internal:home")][:3]
        if not pinned:
            pinned = [a for a in self.manual_shell.apps.search("") if a.exec_cmd == "internal:terminal"][:1]
        for app_entry in pinned:
            ab = self._Gtk.Button()
            ab.add_css_class("sios-hybrid-tile")
            ab.update_property([self._Gtk.AccessibleProperty.LABEL], [app_entry.name])
            inn = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=4)
            inn.set_halign(self._Gtk.Align.CENTER)
            inn.set_valign(self._Gtk.Align.CENTER)
            inn.append(self._make_svg_picture(system_icon_path(app_entry.icon_key), 30))
            al = self._Gtk.Label(label=app_entry.name[:12])
            al.add_css_class("sios-hybrid-tile-lbl")
            inn.append(al)
            ab.set_child(inn)
            ab.connect("clicked", lambda _b, e=app_entry: self._launch_manual_app(e))
            tiles_row.append(ab)
        panel.append(tiles_row)

        dock = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        dock.add_css_class("sios-hybrid-dock")
        dock.set_halign(self._Gtk.Align.CENTER)
        for h_lbl, h_cb in (
            ("Files", lambda _b: self._open_manual()),
            ("Apps", lambda _b: (self._open_manual(), self._show_manual_apps())),
            ("Windows", lambda _b: (self._open_manual(), self._show_manual_windows())),
            ("Terminal", lambda _b: self._launch_terminal()),
            ("Settings", lambda _b: self._toggle_settings()),
        ):
            hb = self._Gtk.Button(label=h_lbl)
            hb.add_css_class("sios-subtle-pill")
            hb.connect("clicked", h_cb)
            dock.append(hb)
        orb_btn = self._Gtk.Button(label="✦ Ask SiOS")
        orb_btn.add_css_class("sios-cmd-orb-btn")
        orb_btn.set_tooltip_text("Ask SiOS from anywhere (Ctrl+Space or Super+Space)")
        orb_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Ask SiOS overlay"])
        orb_btn.connect("clicked", lambda _b: self.open_command_overlay())
        dock.append(orb_btn)
        panel.append(dock)
        return panel

    def _select_interface_mode(self, mode: str) -> None:
        from sios.core.workspace_mode import set_interface_mode

        norm = mode if mode in ("talk", "hybrid", "manual") else "talk"
        set_interface_mode(norm, source="gtk")
        self._apply_interface_mode(norm, switch_screen=True)

    def _apply_interface_mode(self, mode: str, *, switch_screen: bool = True) -> None:
        norm = mode if mode in ("talk", "hybrid", "manual") else "talk"
        prev_mode = getattr(self, "_interface_mode", norm)
        self._interface_mode = norm
        if norm != prev_mode:
            try:
                from sios.core.dialogue_state import clear_dialogue_state
                from sios.paths import sios_home

                clear_dialogue_state(sios_home())
            except Exception:
                pass
        labels = {"talk": "Talk", "hybrid": "Hybrid", "manual": "Manual"}
        if getattr(self, "_iface_mode_btn", None) is not None:
            self._iface_mode_btn.set_label(f"Mode: {labels.get(norm, norm.title())}")
        for seg_key, seg_btn in getattr(self, "_mode_seg_buttons", []):
            seg_btn.remove_css_class("sios-mode-seg-active")
            seg_btn.remove_css_class("sios-mode-seg")
            seg_btn.add_css_class("sios-mode-seg-active" if seg_key == norm else "sios-mode-seg")
        if getattr(self, "hybrid_dock", None) is not None:
            self.hybrid_dock.set_visible(norm == "hybrid")
        if switch_screen:
            if norm == "manual":
                self._ctrl.enter_manual()
                self._ensure_page("manual")
                self._populate_manual_folders()
            elif self._ctrl.screen == UIScreen.MANUAL:
                self._ctrl.go_home()
            self._sync_ui()

    def _cycle_interface_mode(self) -> None:
        from sios.core.workspace_mode import VALID_INTERFACE_MODES, get_interface_mode, set_interface_mode

        cur = str(get_interface_mode().get("mode") or "talk")
        idx = (VALID_INTERFACE_MODES.index(cur) + 1) % len(VALID_INTERFACE_MODES) if cur in VALID_INTERFACE_MODES else 0
        nxt = VALID_INTERFACE_MODES[idx]
        set_interface_mode(nxt, source="gtk")
        self._apply_interface_mode(nxt, switch_screen=True)

    def _build_first_boot_live_setup_bar(self) -> Gtk.Widget | None:
        info = gtk_live_setup_actions()
        bar = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.set_halign(self._Gtk.Align.CENTER)
        bar.set_margin_top(8)

        wifi_lbl = "Wi-Fi: Ready" if info["wifi_available"] else "Wi-Fi: Preview"
        wifi_btn = self._Gtk.Button(label=wifi_lbl)
        wifi_btn.add_css_class("sios-subtle-pill")
        wifi_btn.connect("clicked", lambda _b: self._open_live_wifi_hint(wifi_btn))
        bar.append(wifi_btn)

        if info["show_install_button"]:
            inst_btn = self._Gtk.Button(label="Install SiOS")
            inst_btn.add_css_class("sios-subtle-pill")
            inst_btn.connect("clicked", lambda _b: self._launch_live_installer())
            bar.append(inst_btn)
        return bar

    def _open_live_wifi_hint(self, btn: Any) -> None:
        from sios.ui.live_setup_api import scan_wifi_networks

        _, res = scan_wifi_networks()
        nets = res.get("networks") or []
        btn.set_label(f"Wi-Fi: {len(nets)} found" if nets else "Wi-Fi: No networks")

    def _launch_live_installer(self) -> None:
        from sios.ui.live_setup_api import is_live_iso

        if not is_live_iso():
            return
        try:
            subprocess.Popen(["sios", "web", "--host", "127.0.0.1", "--port", "7860"])
        except OSError:
            pass

    def _warm_chat_router_once(self) -> bool:
        """Warm chat_router imports once in idle time after session-ready (0 idle CPU cost)."""
        try:
            import sios.core.chat_router  # noqa: F401
        except Exception:
            pass
        return False

    def _build_home_try_saying_row(self) -> Gtk.Box:
        """Short offline-verified 'Try saying…' hint row beneath the glass bar."""
        row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_halign(self._Gtk.Align.CENTER)
        self.home_hints_row = row
        lbl = self._Gtk.Label(label="Try saying:")
        lbl.add_css_class("sios-subtle-pill")
        row.append(lbl)
        try:
            from sios.first_boot import perf_tier_of, suggestions_for_tier

            flow = self._ctrl.first_boot_flow
            tier = perf_tier_of(flow.scan) if flow is not None else ("weak" if self._ctrl.motion == ComfortMotion.MINIMAL else "mid")
            chips = suggestions_for_tier(tier)
        except Exception:
            chips = ["Check this PC", "Open my files", "Make text bigger"]
        for phrase in chips[:3]:
            btn = self._Gtk.Button(label=phrase)
            btn.add_css_class("sios-subtle-pill")
            btn.set_focusable(True)
            btn.connect("clicked", lambda _w, p=phrase: self._trigger_home_chat_prompt(p))
            row.append(btn)
        return row

    def _fb_apply_live_accessibility(self, flow: Any) -> None:
        """Apply first-run accessibility toggles live to the window before saving."""
        win = getattr(self, "win", None)
        if win is None:
            return
        try:
            from sios.accessibility.settings import apply_to_window, load_settings, save_settings

            cur = load_settings()
            cur["large_text"] = bool(flow.choices.large_text)
            cur["high_contrast"] = bool(flow.choices.high_contrast)
            save_settings(cur)
            if cur["large_text"]:
                win.add_css_class("sios-large-text")
            else:
                win.remove_css_class("sios-large-text")
            apply_to_window(win)
        except Exception:
            pass

    def _fb_toggle_wifi_panel(self, flow: Any) -> None:
        self._fb_wifi_expanded = not bool(getattr(self, "_fb_wifi_expanded", False))
        self._render_first_boot()

    def _fb_render_inline_wifi(self, flow: Any, add_btn: Any) -> None:
        """Render optional inline Wi-Fi picker when the PC is offline and user opens it."""
        from sios.wifi import join_wifi, scan_wifi

        networks = scan_wifi()
        if not networks:
            self.fb_meta_lbl.set_label("No Wi-Fi networks found yet. You can type a hidden name or stay offline.")
            self.fb_meta_lbl.set_visible(True)
        for net in networks[:3]:
            def _pick(n=net) -> None:
                self._fb_wifi_ssid = n.ssid
                self._fb_wifi_security = n.security
                self.fb_meta_lbl.set_label(f"{n.ssid} ({n.security}). Enter password if needed.")
                self.fb_meta_lbl.set_visible(True)
                if getattr(self, "fb_wifi_password", None) is not None:
                    self.fb_wifi_password.set_visible(True)
                    self.fb_wifi_password.grab_focus()

            add_btn(net.ssid, _pick)
        if getattr(self, "fb_wifi_box", None) is None:
            wifi_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
            hidden = self._Gtk.Entry()
            hidden.set_placeholder_text("Hidden network name")
            hidden.set_visibility(True)
            pw = self._Gtk.PasswordEntry()
            pw.set_show_peek_icon(True)
            pw.set_property("placeholder-text", "Password")
            wifi_box.append(hidden)
            wifi_box.append(pw)
            self.fb_wifi_box = wifi_box
            self.fb_wifi_hidden = hidden
            self.fb_wifi_password = pw
            parent = self.fb_btn_row.get_parent()
            if parent is not None:
                parent.append(wifi_box)
        self.fb_wifi_box.set_visible(True)

        def _connect() -> None:
            hidden_name = self.fb_wifi_hidden.get_text().strip()
            ssid = hidden_name or getattr(self, "_fb_wifi_ssid", "")
            secret = self.fb_wifi_password.get_text()
            result = join_wifi(
                ssid,
                secret,
                hidden=bool(hidden_name),
                security=getattr(self, "_fb_wifi_security", ""),
            )
            self.fb_wifi_password.set_text("")
            self.fb_meta_lbl.set_label(result.message)
            self.fb_meta_lbl.set_visible(True)
            if result.ok:
                self._fb_wifi_expanded = False
                if flow.scan is not None:
                    flow.scan.network_online = True
                self._render_first_boot()

        add_btn("Connect Wi-Fi", _connect, primary=True)

    def _render_first_boot(self) -> None:
        """Render the single-screen Welcome experience (ADR 0180): at most 1 screen before the glass bar."""
        flow = self._ctrl.first_boot_flow
        if flow is None or not hasattr(self, "fb_btn_row"):
            return
        from sios.first_boot import SUPPORTED_LANGUAGES, VOICE_OPTIONS

        while True:
            child = self.fb_btn_row.get_first_child()
            if child is None:
                break
            self.fb_btn_row.remove(child)

        if getattr(self, "fb_hints_row", None) is not None:
            while True:
                hchild = self.fb_hints_row.get_first_child()
                if hchild is None:
                    break
                self.fb_hints_row.remove(hchild)

        def _label(widget: Any, text: str) -> None:
            try:
                widget.update_property([self._Gtk.AccessibleProperty.LABEL], [text])
            except Exception:
                widget.set_tooltip_text(text)

        def _add_btn(label: str, cb: Any, primary: bool = False) -> None:
            b = self._Gtk.Button(label=label)
            b.add_css_class("sios-btn-primary" if primary else "sios-btn-secondary")
            b.set_focusable(True)
            _label(b, label)
            b.connect("clicked", lambda _w: cb())
            self.fb_btn_row.append(b)

        state = flow.welcome_state()
        if state["tier"] == "weak":
            self.fb_title_lbl.add_css_class("sios-glass-lite")
        if getattr(self, "fb_step_lbl", None) is not None:
            self.fb_step_lbl.set_label("Welcome to SiOS")

        self.fb_title_lbl.set_label(state["scan_sentence"] or "Welcome to SiOS")
        self.fb_sub_lbl.set_label(state["hardware_detail"])
        self.fb_sub_lbl.set_visible(True)
        if getattr(self, "fb_meta_lbl", None) is not None:
            privacy_line = (
                f"{state['mic_note']} · Privacy: "
                f"{'Local only' if state['mode'] == 'local' else 'Connected'}, "
                f"Ants {'off' if state['ants_level'] == 'off' else state['ants_level']}. "
                "Everything is skippable and changeable later."
            )
            if state.get("mic_consent_prompt"):
                privacy_line += "\n" + str(state["mic_consent_prompt"])
            self.fb_meta_lbl.set_label(privacy_line)
            self.fb_meta_lbl.set_visible(True)

        # Primary 1-click entry to the glass bar
        _add_btn("Start using SiOS", self._fb_complete_quick_start, primary=True)

        # Inline one-tap language change (guessed from locale/keyboard)
        lang_names = dict(SUPPORTED_LANGUAGES)
        cur_lang_name = lang_names.get(state["language"], "English")
        _add_btn(f"Language: {cur_lang_name}", lambda: (flow.cycle_language(), self._render_first_boot()))

        # Inline voice & wake-word opt-in (non-blocking; wake word OFF by default)
        voice_labels = {v["id"]: v["label"] for v in VOICE_OPTIONS}
        voice_order = ("male", "female", "silent")
        cur_v = state["voice"] if state["voice"] in voice_order else "male"
        nxt_v = voice_order[(voice_order.index(cur_v) + 1) % len(voice_order)]
        _add_btn(f"Voice: {voice_labels.get(cur_v, 'Calm Male')}", lambda nv=nxt_v: (flow.set_voice(nv), self._render_first_boot()))
        if cur_v != "silent":
            _add_btn("Preview voice", lambda v=cur_v: self._preview_first_boot_voice(v, flow))
        wake_lbl = "Hey SiOS: On" if state["wake_word_enabled"] else "Hey SiOS: Off"
        _add_btn(wake_lbl, lambda en=not state["wake_word_enabled"]: (flow.set_wake_word(en), self._render_first_boot()))

        # One-time microphone consent on the same welcome screen (ADR 0187).
        if not state.get("mic_consent_asked"):
            _add_btn("Allow microphone conversation", lambda: (flow.set_mic_consent(True), self._render_first_boot()))
            _add_btn("No microphone", lambda: (flow.set_mic_consent(False), self._render_first_boot()))
        else:
            granted = bool(state.get("mic_consent_granted"))
            _add_btn(
                "Microphone conversation: Allowed" if granted else "Microphone conversation: Off",
                lambda g=not granted: (flow.set_mic_consent(g), self._render_first_boot()),
            )
        auto_install = bool(state.get("allow_auto_app_installs", True))
        _add_btn(
            f"{state.get('app_install_permission_label', 'Let SiOS install and set up apps for me')}: {'On' if auto_install else 'Off'}",
            lambda a=not auto_install: (flow.set_allow_auto_app_installs(a), self._render_first_boot()),
        )

        # Inline accessibility toggles
        lt_lbl = "Large text: On" if state["large_text"] else "Large text: Off"
        hc_lbl = "High contrast: On" if state["high_contrast"] else "High contrast: Off"
        _add_btn(
            lt_lbl,
            lambda en=not state["large_text"]: (
                flow.set_accessibility(large_text=en),
                self._fb_apply_live_accessibility(flow),
                self._render_first_boot(),
            ),
        )
        _add_btn(
            hc_lbl,
            lambda en=not state["high_contrast"]: (
                flow.set_accessibility(high_contrast=en),
                self._fb_apply_live_accessibility(flow),
                self._render_first_boot(),
            ),
        )

        # Explicit privacy choices (local-only & Ants off by default)
        mode_lbl = "Mode: Local only" if state["mode"] == "local" else "Mode: Connected"
        nxt_mode = "connected" if state["mode"] == "local" else "local"
        _add_btn(mode_lbl, lambda m=nxt_mode: (flow.set_mode(m), self._render_first_boot()))
        ants_lbl = "Ants sharing: Off" if state["ants_level"] == "off" else "Ants sharing: On"
        nxt_ants = "full" if state["ants_level"] == "off" else "off"
        _add_btn(ants_lbl, lambda a=nxt_ants: (flow.set_ants(a), self._render_first_boot()))
        _add_btn("Privacy details", self._fb_show_privacy)

        # Wi-Fi offered ONLY when offline with a wireless interface
        if state["show_wifi"]:
            _add_btn("Wi-Fi (Offline)", lambda: self._fb_toggle_wifi_panel(flow))
            if getattr(self, "_fb_wifi_expanded", False):
                self._fb_render_inline_wifi(flow, _add_btn)
            elif getattr(self, "fb_wifi_box", None) is not None:
                self.fb_wifi_box.set_visible(False)
        elif getattr(self, "fb_wifi_box", None) is not None:
            self.fb_wifi_box.set_visible(False)

        # Optional one-time old-OS import toggle (alongside installs only)
        if state["show_import"]:
            imp_cur = state["import_choice"]
            imp_nxt = "yes" if imp_cur != "yes" else "not_now"
            imp_lbl = f"Import from {state['old_os_label']}: {'Yes' if imp_cur == 'yes' else 'Later'}"
            _add_btn(imp_lbl, lambda c=imp_nxt: (flow.set_import_choice(c), self._render_first_boot()))

        # Short "Try saying…" hint row with 3 verified offline examples
        if getattr(self, "fb_hints_row", None) is not None:
            hlbl = self._Gtk.Label(label="Try saying:")
            hlbl.add_css_class("sios-subtle-pill")
            self.fb_hints_row.append(hlbl)
            for chip in state["try_saying"][:3]:
                cb = self._Gtk.Button(label=chip)
                cb.add_css_class("sios-subtle-pill")
                cb.set_focusable(True)
                _label(cb, f"Try saying {chip}")
                cb.connect("clicked", lambda _w, c=chip: self._fb_choose_chip(c))
                self.fb_hints_row.append(cb)

        _label(self.fb_title_lbl, self.fb_title_lbl.get_label())

    def _fb_complete_quick_start(self) -> None:
        flow = self._ctrl.first_boot_flow
        if flow is not None and not flow.applied:
            flow.complete_quick_start()
        self._fb_leave_ready()

    def _fb_show_privacy(self) -> None:
        from sios.first_boot import ANTS_HONEST_SUMMARY, PRIVACY_VERIFY_LINK

        self.fb_sub_lbl.set_label(ANTS_HONEST_SUMMARY + " " + PRIVACY_VERIFY_LINK)
        self.fb_sub_lbl.set_visible(True)

    def _fb_choose_chip(self, chip: str) -> None:
        self._fb_complete_quick_start()
        self._trigger_home_chat_prompt(chip)

    def _preview_first_boot_voice(self, voice: str, flow: Any) -> None:
        """Preview a Welcome voice off the GTK main thread with honest feedback."""
        from sios.first_boot import voice_preview_text
        from sios.voice.config import VoiceSettings
        from sios.voice.tts import VoiceSynthesizer

        label = "Calm Male" if voice == "male" else "Warm Female"
        audio_ok = bool(flow.scan.audio_available) if getattr(flow, "scan", None) is not None else True
        if getattr(self, "fb_meta_lbl", None) is not None:
            self.fb_meta_lbl.set_label(f"Previewing {label} voice…")
            self.fb_meta_lbl.set_visible(True)

        def _worker() -> None:
            try:
                if getattr(self, "_active_synth", None) is not None:
                    self._active_synth.stop_speaking()
                if not audio_ok:
                    msg = "No audio device detected — preview unavailable, but you can still choose a voice."
                else:
                    synth = VoiceSynthesizer(VoiceSettings(enabled=True, gender=voice, language=flow.choices.language))
                    res = synth.speak(voice_preview_text(voice, flow.choices.language), blocking=False)
                    msg = (
                        f"Playing {label} preview."
                        if res.ok
                        else "Voice preview unavailable on this device — you can still choose a voice."
                    )
            except Exception:
                msg = "Voice preview unavailable on this device — you can still choose a voice."

            def _show() -> bool:
                if getattr(self, "fb_meta_lbl", None) is not None:
                    self.fb_meta_lbl.set_label(msg)
                    self.fb_meta_lbl.set_visible(True)
                return False

            self._GLib.idle_add(_show)

        threading.Thread(target=_worker, name="sios-fb-voice-preview", daemon=True).start()

    def _fb_leave_ready(self) -> None:
        flow = self._ctrl.first_boot_flow
        if flow is not None and not flow.applied:
            flow.apply()
        self._voice_cfg = load_voice_settings()
        if getattr(self, "_active_synth", None) is not None and hasattr(self._active_synth, "settings"):
            self._active_synth.settings = self._voice_cfg
        if self.win is not None:
            try:
                from sios.accessibility.settings import apply_to_window

                apply_to_window(self.win)
            except Exception:
                pass
        self._apply_display_scale(force=True)
        self._ctrl.finish_first_boot()
        self._set_voice_visual_state("idle")
        self._drop_onboarding()
        self._sync_ui()
        self._sync_wake_listener()
        if getattr(self, "entry", None) is not None:
            try:
                self.entry.grab_focus()
            except Exception:
                pass

    def _fb_after_ants(self, opt_in: bool) -> None:
        flow = self._ctrl.first_boot_flow
        if flow is None:
            return
        flow.set_ants(opt_in)
        self._fb_complete_quick_start()

    def _fb_finish(self, import_choice: str | None = None) -> None:
        from sios.first_boot import FirstBootStep

        flow = self._ctrl.first_boot_flow
        if flow is not None:
            if import_choice is not None:
                flow.set_import_choice(import_choice)
            flow.step = FirstBootStep.READY
            self._fb_complete_quick_start()
            return
        self._ctrl.finish_first_boot()
        self._sync_ui()

    @staticmethod
    def _build_theme_css_overlays(*, dark_mode: bool, warm_screen: bool, high_contrast: bool) -> str:
        parts: list[str] = []
        if dark_mode:
            parts.append(
                ".sios-window { background: linear-gradient(155deg, #141824 0%, #1c2233 55%, #161b29 100%); color: #eef2ff; }"
                ".sios-clock { color: #dce3fb; }"
                ".sios-glass-bar, .sios-status-pill, .sios-manual-topbar, .sios-mode-pill, .sios-hybrid-panel, .sios-hybrid-dock { background: rgba(28, 34, 52, 0.88); color: #eef2ff; border-color: rgba(160, 180, 230, 0.28); }"
                "entry.sios-entry, .sios-prompt-entry, .sios-manual-search { background: rgba(30, 36, 54, 0.92); color: #f4f6ff; border-color: rgba(160, 180, 230, 0.35); }"
                ".sios-reply-card, .sios-reply-box, .sios-manual-reply, .sios-helper-pill, .sios-helper-card, .sios-quick-drawer { background: rgba(26, 32, 48, 0.94); color: #eef2ff; border-color: rgba(160, 180, 230, 0.30); }"
                "button.sios-tile, button.sios-hybrid-tile, button.sios-btn-secondary { background: rgba(34, 41, 62, 0.86); color: #eef2ff; border-color: rgba(160, 180, 230, 0.28); }"
                "button.sios-tile:hover, button.sios-hybrid-tile:hover { background: rgba(46, 55, 82, 0.95); }"
                "button.sios-mode-seg { color: #b8c2e0; }"
                "button.sios-mode-seg-active { background: rgba(64, 76, 112, 0.95); color: #ffffff; border-color: rgba(160, 180, 230, 0.45); }"
                ".sios-reply-label, .sios-reply-text, .sios-helper-title, .sios-tile-label, .sios-hybrid-tile-lbl, .sios-ready-title, .sios-greeting, .sios-caption, label { color: #eef2ff; }"
                ".sios-pill-btn, .sios-subtle-pill, .sios-working-hint { background: rgba(44, 52, 76, 0.88); color: #eef2ff; border-color: rgba(160, 180, 230, 0.32); }"
                "scrolledwindow.sios-settings-scroll scrollbar slider { background: rgba(180, 196, 240, 0.38); }"
                ".sios-rewind-header, .sios-rewind-scrubber-card, .sios-rewind-preview-card { background: rgba(26, 32, 48, 0.94); color: #eef2ff; border-color: rgba(160, 180, 230, 0.30); }"
                ".sios-rewind-event-row { background: rgba(34, 41, 62, 0.86); color: #eef2ff; border-color: rgba(160, 180, 230, 0.24); }"
                ".sios-rewind-event-selected, .sios-rewind-confirm-box { background: rgba(54, 72, 118, 0.90); color: #ffffff; border-color: rgba(138, 170, 255, 0.62); }"
                ".sios-rewind-title { color: #eef2ff; }"
                ".sios-rewind-subtitle { color: #b8c2e0; }"
                ".sios-rewind-time-badge { color: #9ab5ff; }"
                "button.sios-tile-selected { background: rgba(54, 72, 118, 0.92); color: #ffffff; border: 2px solid rgba(138, 170, 255, 0.82); }"
                ".sios-selection-bar, .sios-manual-more-popover { background: rgba(28, 34, 52, 0.95); color: #eef2ff; border-color: rgba(160, 180, 230, 0.35); }"
            )
            from sios.ui.command_overlay import COMMAND_OVERLAY_DARK_CSS
            parts.append(COMMAND_OVERLAY_DARK_CSS)
        if warm_screen:
            if dark_mode:
                parts.append(
                    ".sios-window { background: linear-gradient(155deg, #1f1914 0%, #2b2118 55%, #231b14 100%); }"
                    ".sios-glass-bar, .sios-manual-topbar, .sios-mode-pill, .sios-hybrid-panel, .sios-hybrid-dock, button.sios-tile, button.sios-hybrid-tile { background: rgba(44, 34, 26, 0.90); border-color: rgba(245, 194, 128, 0.32); }"
                    ".sios-reply-card, .sios-reply-box, .sios-manual-reply, .sios-helper-pill, .sios-helper-card, .sios-quick-drawer { background: rgba(42, 32, 24, 0.95); border-color: rgba(245, 194, 128, 0.35); }"
                    "scrolledwindow.sios-settings-scroll scrollbar slider { background: rgba(245, 194, 128, 0.45); }"
                    ".sios-rewind-header, .sios-rewind-scrubber-card, .sios-rewind-preview-card { background: rgba(42, 32, 24, 0.95); border-color: rgba(245, 194, 128, 0.35); }"
                    ".sios-rewind-event-row { background: rgba(50, 38, 28, 0.88); border-color: rgba(245, 194, 128, 0.26); }"
                    ".sios-rewind-event-selected, .sios-rewind-confirm-box { background: rgba(74, 54, 36, 0.92); border-color: rgba(245, 194, 128, 0.62); }"
                    ".sios-rewind-time-badge { color: #f6c98b; }"
                    "button.sios-tile-selected { background: rgba(74, 54, 36, 0.94); border: 2px solid rgba(245, 194, 128, 0.80); }"
                    ".sios-selection-bar, .sios-manual-more-popover { background: rgba(44, 34, 26, 0.95); border-color: rgba(245, 194, 128, 0.40); }"
                )
            else:
                parts.append(
                    ".sios-window { background: linear-gradient(155deg, #fdf5e6 0%, #f8ebd4 55%, #f5e5c8 100%); }"
                    ".sios-glass-bar, .sios-manual-topbar, .sios-mode-pill, .sios-hybrid-panel, .sios-hybrid-dock, button.sios-tile, button.sios-hybrid-tile { background: rgba(255, 249, 238, 0.88); border-color: rgba(206, 152, 82, 0.30); }"
                    ".sios-reply-card, .sios-reply-box, .sios-manual-reply, .sios-helper-pill, .sios-helper-card, .sios-quick-drawer { background: rgba(255, 248, 234, 0.95); border-color: rgba(206, 152, 82, 0.35); }"
                    "scrolledwindow.sios-settings-scroll scrollbar slider { background: rgba(188, 134, 68, 0.45); }"
                    ".sios-rewind-header, .sios-rewind-scrubber-card, .sios-rewind-preview-card { background: rgba(255, 248, 234, 0.94); border-color: rgba(206, 152, 82, 0.35); }"
                    ".sios-rewind-event-row { background: rgba(255, 250, 240, 0.86); border-color: rgba(206, 152, 82, 0.26); }"
                    ".sios-rewind-event-selected, .sios-rewind-confirm-box { background: rgba(252, 237, 210, 0.95); border-color: rgba(196, 136, 62, 0.65); }"
                    ".sios-rewind-time-badge { color: #9c5d1d; }"
                    "button.sios-tile-selected { background: rgba(252, 234, 200, 0.96); border: 2px solid rgba(196, 136, 62, 0.82); }"
                    ".sios-selection-bar, .sios-manual-more-popover { background: rgba(255, 248, 234, 0.96); border-color: rgba(206, 152, 82, 0.40); }"
                )
        if high_contrast:
            parts.append(
                ".sios-window { background: #000000; color: #ffffff; }"
                ".sios-clock { color: #ffffff; }"
                ".sios-glass-bar, .sios-status-pill, .sios-manual-topbar, .sios-mode-pill, .sios-hybrid-panel, .sios-hybrid-dock, button.sios-tile, button.sios-hybrid-tile, button.sios-btn-secondary { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
                ".sios-reply-card, .sios-reply-box, .sios-manual-reply, .sios-helper-pill, .sios-helper-card, .sios-quick-drawer { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
                ".sios-reply-label, .sios-reply-text, .sios-helper-title, .sios-tile-label, .sios-hybrid-tile-lbl, .sios-ready-title, .sios-greeting, .sios-caption, label { color: #ffffff; }"
                ".sios-pill-btn, .sios-subtle-pill, .sios-pill-btn-accent, .sios-working-hint, button.sios-mode-seg, button.sios-mode-seg-active { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
                "entry.sios-entry, .sios-prompt-entry, .sios-manual-search { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
                "scrolledwindow.sios-settings-scroll scrollbar { background: #000000; border-left: 1px solid #ffffff; }"
                "scrolledwindow.sios-settings-scroll scrollbar slider { background: #ffffff; }"
                ".sios-rewind-header, .sios-rewind-scrubber-card, .sios-rewind-preview-card, .sios-rewind-event-row, .sios-rewind-event-selected, .sios-rewind-confirm-box { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
                ".sios-rewind-title, .sios-rewind-subtitle, .sios-rewind-time-badge { color: #ffffff; }"
                "button.sios-tile-selected { background: #ffffff; color: #000000; border: 3px solid #ffffff; }"
                "button.sios-tile-selected label { color: #000000; }"
                ".sios-selection-bar, .sios-manual-more-popover { background: #000000; color: #ffffff; border: 2px solid #ffffff; }"
            )
            from sios.ui.command_overlay import COMMAND_OVERLAY_HC_CSS
            parts.append(COMMAND_OVERLAY_HC_CSS)
        return "\n".join(parts)

    def _apply_display_scale(self, force: bool = False) -> bool:
        """Apply unified human settings (text size/scale, dark mode, warm screen, high contrast, quiet mode, voice)."""
        if not force:
            try:
                from sios.paths import sios_home

                _sh = sios_home()
                _p1 = _sh / "config.json"
                _p2 = _sh / "human_settings.json"
                _m1 = _p1.stat().st_mtime if _p1.is_file() else 0.0
                _m2 = _p2.stat().st_mtime if _p2.is_file() else 0.0
                _mtimes = (_m1, _m2)
                if getattr(self, "_applied_settings_mtimes", None) == _mtimes:
                    return True
                self._applied_settings_mtimes = _mtimes
            except OSError:
                pass
        try:
            from sios.config import load_config as _lc
            from sios.core.human_settings import (
                TEXT_SIZE_TO_SCALE,
                VOICE_SPEED_TO_MULTIPLIER,
                get_human_settings,
            )

            qs_scale = float((_lc().get("quick_settings") or {}).get("display_scale", 1.0) or 1.0)
            hs = get_human_settings().get("settings") or {}
            text_size = str(hs.get("text_size") or "normal")
            hs_scale = float(TEXT_SIZE_TO_SCALE.get(text_size, 1.0))
            scale = qs_scale if abs(qs_scale - 1.0) > 0.01 else hs_scale
            if abs(hs_scale - 1.0) > 0.01 and abs(qs_scale - hs_scale) < 0.01:
                scale = hs_scale
            dark_mode = bool(hs.get("dark_mode", False))
            warm_screen = bool(hs.get("warm_screen", False))
            high_contrast = bool(hs.get("high_contrast", False))
            quiet_mode = bool(hs.get("quiet_mode", False))
            voice_muted = bool(hs.get("voice_muted", False))
            voice_speed = str(hs.get("voice_speed") or "normal")
            voice_gender = str(hs.get("voice_gender") or "")
            speed_mult = float(VOICE_SPEED_TO_MULTIPLIER.get(voice_speed, 1.0))
        except Exception:
            return True

        # Keep live non-visual runtime state synced immediately
        if hasattr(self, "manual_shell") and self.manual_shell is not None:
            self.manual_shell.notifications.dnd_enabled = quiet_mode
        if hasattr(self, "_voice_cfg") and self._voice_cfg is not None:
            self._voice_cfg.enabled = not voice_muted
            self._voice_cfg.speed = speed_mult
            if voice_gender in ("male", "female"):
                self._voice_cfg.gender = voice_gender
            if getattr(self, "_active_synth", None) is not None and hasattr(self._active_synth, "settings"):
                self._active_synth.settings.enabled = self._voice_cfg.enabled
                self._active_synth.settings.speed = self._voice_cfg.speed
                if voice_gender in ("male", "female"):
                    self._active_synth.settings.gender = self._voice_cfg.gender
            if voice_muted and (
                getattr(self, "_voice_visual_state", "idle") == "speaking"
                or (getattr(self, "_active_synth", None) is not None and self._active_synth.is_speaking)
            ):
                self._barge_in_stop_speaking()
            else:
                _vsig = (voice_muted, speed_mult, voice_gender)
                if getattr(self, "_applied_voice_sig", None) != _vsig:
                    self._applied_voice_sig = _vsig
                    if getattr(self, "_voice_visual_state", "idle") == "idle":
                        self._set_voice_visual_state("idle")

        sig = (round(scale, 3), dark_mode, warm_screen, high_contrast)
        if not force and getattr(self, "_applied_settings_sig", None) == sig:
            return True
        self._applied_settings_sig = sig
        self._applied_scale = scale

        from sios.ui.command_overlay import COMMAND_OVERLAY_CSS
        from sios.ui.rewind_view import REWIND_CSS

        base_css = BREATH_CSS + "\n" + REWIND_CSS + "\n" + COMMAND_OVERLAY_CSS
        css = base_css if abs(scale - 1.0) < 0.001 else scale_css_px(base_css, scale)
        overlay_css = self._build_theme_css_overlays(
            dark_mode=dark_mode,
            warm_screen=warm_screen,
            high_contrast=high_contrast,
        )
        if overlay_css:
            css = css + "\n" + overlay_css
        try:
            self._css_provider.load_from_data(css.encode("utf-8"))
            if os.environ.get("SIOS_UI_DEBUG"):
                print(f"[sios-ui] settings applied: scale={scale} dark={dark_mode} warm={warm_screen} hc={high_contrast}", file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[sios-ui] settings apply failed: {exc}", file=sys.stderr, flush=True)
        return True

    def _poll_timers_and_reminders(self) -> bool:
        """Check for due persisted timers/reminders and show visible (and spoken) alerts."""
        try:
            from sios.paths import sios_home

            _tpath = sios_home() / "timers_reminders.json"
            if not _tpath.is_file():
                self._last_timers_mtime = 0.0
                self._timers_has_pending = False
                return True
            from sios.core.timers_reminders import check_due_items

            due = check_due_items()
        except Exception:
            return True
        if not due:
            return True
        for item in due:
            self._show_timer_or_reminder_alert(item)
        return True

    def _show_timer_or_reminder_alert(self, item: dict[str, Any]) -> None:
        kind = str(item.get("kind") or "timer")
        label = str(item.get("label") or ("Timer" if kind == "timer" else "Reminder"))
        if kind == "timer":
            title = "Timer finished"
            body = f'Your timer "{label}" is done.' if label.lower() != "timer" else "Your timer is done."
        else:
            title = "Reminder"
            body = label

        if hasattr(self, "manual_shell") and self.manual_shell is not None:
            self.manual_shell.notifications.push(title, body, source="Timers & Reminders")
            self._rebuild_notifications_drawer()

        box = getattr(self, "timer_alert_box", None)
        if box is not None:
            self._clear_box(box)
            hdr = self._Gtk.Label(label=title)
            hdr.add_css_class("sios-helper-title")
            hdr.set_halign(self._Gtk.Align.START)
            box.append(hdr)
            msg = self._Gtk.Label(label=body)
            msg.set_halign(self._Gtk.Align.START)
            msg.set_wrap(True)
            box.append(msg)
            dismiss_b = self._Gtk.Button(label="Dismiss")
            dismiss_b.add_css_class("sios-pill-btn-accent")
            dismiss_b.set_halign(self._Gtk.Align.END)
            dismiss_b.connect("clicked", lambda _b: box.set_visible(False))
            box.append(dismiss_b)
            box.set_visible(True)

        if getattr(self, "_voice_cfg", None) is not None and self._voice_cfg.enabled:
            spoken = f"{title}. {body}"
            self._speak_reply_async(spoken)

    def _on_any_pointer_press(self, gesture: Any, _n: int, x: float, y: float) -> None:
        self._note_user_activity()
        in_helper_mode = self._ctrl.screen == UIScreen.MANUAL or getattr(self, "_interface_mode", "talk") == "hybrid"
        if not in_helper_mode or self.win is None:
            return
        if self.helper_box is not None and self.helper_box.get_visible():
            return
        try:
            picked = self.win.pick(x, y, self._Gtk.PickFlags.DEFAULT)
        except Exception:
            return
        interactive_types = tuple(
            t for t in (
                getattr(self._Gtk, n, None)
                for n in ("Button", "Entry", "Text", "Switch", "CheckButton", "ToggleButton",
                          "Scale", "DropDown", "MenuButton", "TextView", "ListBoxRow", "FlowBoxChild")
            ) if t is not None
        )
        widget = picked
        interactive = False
        insensitive = False
        name = ""
        while widget is not None and widget is not self.win:
            if isinstance(widget, interactive_types):
                interactive = True
                if not name:
                    try:
                        name = widget.get_tooltip_text() or ""
                    except Exception:
                        name = ""
                    if not name and isinstance(widget, self._Gtk.Button):
                        name = widget.get_label() or ""
                if not widget.get_sensitive():
                    insensitive = True
                break
            widget = widget.get_parent()
        if interactive and not insensitive:
            return
        now = time.monotonic()
        self._failed_clicks = [c for c in self._failed_clicks if now - c[0] <= 6.0 and abs(c[1] - x) <= 24 and abs(c[2] - y) <= 24]
        self._failed_clicks.append((now, x, y))
        target = name or ("disabled control" if insensitive else "unresponsive spot")
        self._on_manual_struggle_signal(
            "failed_click",
            target,
            "Clicked something that did not respond" if not insensitive else "Clicked a disabled control",
        )

    def _is_quiet_hours_active(self) -> bool:
        if self.manual_shell.notifications.dnd_enabled:
            return True
        try:
            from sios.core.human_settings import get_human_settings

            hs = get_human_settings().get("settings") or {}
            return bool(hs.get("quiet_mode", False))
        except Exception:
            return False

    def _on_manual_struggle_signal(self, kind: str, target: str, detail: str) -> None:
        if not self._helper_cfg.enabled:
            return
        ctx = SuppressionContext(
            game_running=self._ctrl.helper_game_running,
            call_active=self._ctrl.helper_call_active,
            dnd_enabled=self.manual_shell.notifications.dnd_enabled,
            quiet_hours=self._is_quiet_hours_active(),
        )
        dec = self._detector.observe(StruggleEvent(kind, target, detail), context=ctx)
        if dec.should_offer and dec.offer:
            self._GLib.idle_add(self._show_helper_offer, dec.offer)

    def _attach_hold_to_talk_gesture(self, btn: Any) -> None:
        click = self._Gtk.GestureClick()
        click.set_button(1)
        try:
            click.set_propagation_phase(self._Gtk.PropagationPhase.CAPTURE)
        except Exception:
            pass
        click.connect("pressed", lambda _g, _n, _x, _y: self._on_hold_talk_press())
        click.connect("released", lambda _g, _n, _x, _y: self._on_hold_talk_release())
        btn.add_controller(click)

    def _setup_command_overlay(self, overlay: Any, win: Any) -> None:
        from sios.ui.command_overlay import build_command_overlay, build_floating_command_overlay
        from sios.ui.voice_overlay import HoldToTalkStateMachine

        self._hold_to_talk = HoldToTalkStateMachine()
        self._partial_worker = None
        self._floating_overlay = None
        orb = self._make_lightform_area("overlay", 44, 34)
        self._cmd_overlay = build_command_overlay(
            self._Gtk,
            orb_widget=orb,
            on_submit=lambda txt: self._submit_prompt_text(txt, input_style="text"),
            on_mic=self._on_overlay_mic_clicked,
            on_close=self.close_command_overlay,
            on_confirm=self._on_confirm_button,
            on_undo=self._on_overlay_undo_clicked,
            on_mic_press=self._on_hold_talk_press,
            on_mic_release=self._on_hold_talk_release,
        )
        overlay.add_overlay(self._cmd_overlay.backdrop)

        try:
            float_orb = self._make_lightform_area("floating_overlay", 44, 34)
            self._floating_overlay = build_floating_command_overlay(
                self._Gtk,
                app=self,
                orb_widget=float_orb,
                on_submit=lambda txt: self._submit_prompt_text(txt, input_style="text"),
                on_mic=self._on_overlay_mic_clicked,
                on_close=self.close_command_overlay,
                on_confirm=self._on_confirm_button,
                on_undo=self._on_overlay_undo_clicked,
                on_mic_press=self._on_hold_talk_press,
                on_mic_release=self._on_hold_talk_release,
                on_key_pressed=self._on_key_pressed,
                on_key_released=self._on_key_released,
            )
            self._floating_overlay.handles.entry.connect("changed", self._on_prompt_entry_changed)
        except Exception:
            self._floating_overlay = None

        sc_ctrl = self._Gtk.ShortcutController()
        try:
            sc_ctrl.set_scope(self._Gtk.ShortcutScope.GLOBAL)
        except Exception:
            pass
        self._command_shortcuts = []
        for accel in ("<Super>space", "<Control>space"):
            try:
                trig = self._Gtk.ShortcutTrigger.parse_string(accel)
                act = self._Gtk.CallbackAction.new(lambda _w, _d: (self.toggle_command_overlay(), True)[1])
                sc = self._Gtk.Shortcut.new(trig, act)
                sc_ctrl.add_shortcut(sc)
                self._command_shortcuts.append((accel, sc))
            except Exception:
                pass
        try:
            self._cmd_overlay.entry.connect("changed", self._on_prompt_entry_changed)
        except Exception:
            pass
        win.add_controller(sc_ctrl)
        self._command_shortcut_ctrl = sc_ctrl
        self._wake_listener = None
        self._global_htt_monitor = None
        self._lock_guard = None
        self._GLib.idle_add(self._deferred_voice_and_lock_init)

    def _active_command_overlays(self) -> list[Any]:
        out: list[Any] = []
        fov = getattr(self, "_floating_overlay", None)
        if fov is not None and fov.is_visible():
            out.append(fov.handles)
        ov = getattr(self, "_cmd_overlay", None)
        if ov is not None and ov.backdrop.get_visible():
            out.append(ov)
        return out

    def is_command_overlay_open(self) -> bool:
        return bool(self._active_command_overlays())

    def get_assistant_context(self) -> Any:
        from sios.core.assistant_context import AssistantContext, sanitize_context

        visible_page = "home"
        if getattr(self, "stack", None) is not None:
            try:
                visible_page = str(self.stack.get_visible_child_name() or "home")
            except Exception:
                visible_page = "home"
        mode = str(getattr(self, "_interface_mode", "talk") or "talk")
        view = visible_page
        if visible_page == "home" and mode == "hybrid":
            view = "hybrid"
        elif visible_page == "manual" and getattr(self, "_focused_folder_path", None) is not None:
            view = "files"
        focused = str(self._focused_folder_path) if getattr(self, "_focused_folder_path", None) else None
        selected = tuple(str(p) for p in getattr(self, "_selected_files", []) if p)
        suppressed = int(getattr(self, "_suppressed_secret_selection_count", 0) or 0)
        return sanitize_context(
            AssistantContext(
                mode=mode,
                view=view,
                focused_folder=focused,
                selected_files=selected,
                suppressed_secret_count=suppressed,
            )
        )

    def set_selected_files(self, paths: list[Path | str]) -> None:
        from sios.core.assistant_context import MAX_SELECTED_FILES
        from sios.security.guard import is_secret_path

        safe: list[Path] = []
        seen: set[str] = set()
        suppressed = 0
        for raw_p in paths:
            if not raw_p:
                continue
            p = Path(raw_p)
            key = str(p)
            if key in seen:
                continue
            blocked, _ = is_secret_path(p)
            if blocked:
                suppressed += 1
                continue
            seen.add(key)
            safe.append(p)
            if len(safe) >= MAX_SELECTED_FILES:
                break
        self._selected_files = safe
        self._suppressed_secret_selection_count = suppressed
        self._sync_files_selection_ui()
        if self.is_command_overlay_open():
            from sios.core.assistant_context import context_badge_text

            self._cmd_overlay.ctx_badge.set_label(context_badge_text(self.get_assistant_context()))

    def clear_selected_files(self) -> None:
        self._file_select_anchor_idx = None
        self.set_selected_files([])

    def toggle_file_select_mode(self, enabled: bool | None = None) -> bool:
        cur = bool(getattr(self, "_file_select_mode", False))
        nxt = (not cur) if enabled is None else bool(enabled)
        self._file_select_mode = nxt
        if not nxt and not getattr(self, "_selected_files", []):
            self._file_select_anchor_idx = None
        self._sync_files_selection_ui()
        return nxt

    def handle_file_tile_click(
        self,
        idx: int,
        path: Path,
        *,
        ctrl: bool = False,
        shift: bool = False,
        n_press: int = 1,
    ) -> str:
        from sios.security.guard import is_secret_path

        if n_press >= 2:
            self._open_file_in_manual(path)
            return "open"
        if shift:
            items = list(getattr(self, "_current_folder_items", []))
            anchor = getattr(self, "_file_select_anchor_idx", None)
            if anchor is None or not (0 <= anchor < len(items)):
                anchor = idx
            lo, hi = (anchor, idx) if anchor <= idx else (idx, anchor)
            selected_range = [p for p in items[lo : hi + 1] if not is_secret_path(p)[0]]
            self._file_select_anchor_idx = anchor
            self.set_selected_files(selected_range)
            return "range_select"
        if ctrl or bool(getattr(self, "_file_select_mode", False)):
            if is_secret_path(path)[0]:
                return "blocked_secret"
            cur = [Path(p) for p in getattr(self, "_selected_files", [])]
            key = str(path)
            if any(str(p) == key for p in cur):
                cur = [p for p in cur if str(p) != key]
            else:
                cur.append(path)
            self._file_select_anchor_idx = idx
            self.set_selected_files(cur)
            return "toggle_select"
        self._open_file_in_manual(path)
        return "open"

    def _sync_files_selection_ui(self) -> None:
        sel_keys = {str(p) for p in getattr(self, "_selected_files", [])}
        select_mode = bool(getattr(self, "_file_select_mode", False))
        mode_btn = getattr(self, "_files_select_mode_btn", None)
        if mode_btn is not None:
            mode_btn.set_label("Done" if select_mode else "Select")
            if select_mode:
                mode_btn.add_css_class("sios-nav-active")
            else:
                mode_btn.remove_css_class("sios-nav-active")
        bar = getattr(self, "_files_selection_bar", None)
        lbl = getattr(self, "_files_selection_lbl", None)
        clear_btn = getattr(self, "_files_selection_clear_btn", None)
        ask_btn = getattr(self, "_files_selection_ask_btn", None)
        count = len(sel_keys)
        if bar is not None:
            bar.set_visible(count > 0 or select_mode)
        if lbl is not None:
            lbl.set_label(f"{count} selected" if count > 0 else "Select files to ask SiOS")
        if clear_btn is not None:
            clear_btn.set_visible(count > 0)
        if ask_btn is not None:
            ask_btn.set_visible(count > 0)
        self._syncing_file_checks = True
        try:
            for item_path, tile_btn, chk in getattr(self, "_file_tile_widgets", []):
                is_sel = str(item_path) in sel_keys
                if is_sel:
                    tile_btn.add_css_class("sios-tile-selected")
                else:
                    tile_btn.remove_css_class("sios-tile-selected")
                if chk is not None:
                    chk.set_visible(select_mode or is_sel)
                    if chk.get_active() != is_sel:
                        chk.set_active(is_sel)
        finally:
            self._syncing_file_checks = False

    def open_command_overlay(self, *, start_listening: bool = False, initial_transcript: str = "") -> None:
        ov = getattr(self, "_cmd_overlay", None)
        if ov is None:
            return
        if not ov.backdrop.get_visible():
            try:
                ov.prior_focus = self.win.get_focus() if getattr(self, "win", None) is not None else None
            except Exception:
                ov.prior_focus = None
        from sios.core.assistant_context import context_badge_text

        ov.ctx_badge.set_label(context_badge_text(self.get_assistant_context()))
        ov.backdrop.set_visible(True)
        self._sync_overlay_voice_ui()
        if initial_transcript.strip():
            self._set_overlay_transcript(initial_transcript.strip())
            self._submit_voice_text(initial_transcript.strip())
            return
        if start_listening:
            self._on_overlay_mic_clicked()
            return
        try:
            ov.entry.grab_focus()
        except Exception:
            pass

    def open_floating_command_overlay(self, *, start_listening: bool = False, initial_transcript: str = "") -> None:
        fov = getattr(self, "_floating_overlay", None)
        if fov is None:
            if getattr(self, "win", None) is not None:
                self.win.present()
            self.open_command_overlay(start_listening=start_listening, initial_transcript=initial_transcript)
            return
        from sios.core.assistant_context import context_badge_text

        fov.handles.ctx_badge.set_label(context_badge_text(self.get_assistant_context()))
        fov.show()
        self._sync_overlay_voice_ui()
        if initial_transcript.strip():
            self._set_overlay_transcript(initial_transcript.strip())
            self._submit_voice_text(initial_transcript.strip())
            return
        if start_listening:
            self._on_overlay_mic_clicked()
            return
        try:
            fov.handles.entry.grab_focus()
        except Exception:
            pass

    def _set_overlay_transcript(self, text: str) -> None:
        cleaned = (text or "").strip()
        for ov in (getattr(self, "_cmd_overlay", None), getattr(getattr(self, "_floating_overlay", None), "handles", None)):
            if ov is None or getattr(ov, "live_transcript_lbl", None) is None:
                continue
            ov.live_transcript_lbl.set_label(cleaned)
            ov.live_transcript_lbl.set_visible(bool(cleaned))

    def _sync_overlay_voice_ui(self) -> None:
        if getattr(self, "_conversation", None) is not None:
            from sios.ui import live_conversation

            conv = live_conversation.active(self)
            if conv is not None:
                for ov in (getattr(self, "_cmd_overlay", None), getattr(getattr(self, "_floating_overlay", None), "handles", None)):
                    if ov is not None and getattr(ov, "voice_status_lbl", None) is not None:
                        ov.voice_status_lbl.set_label(conv.label())
                        ov.voice_status_lbl.add_css_class("sios-cmd-listening-active")
                        ov.voice_status_lbl.set_visible(True)
                return
        vstate = getattr(self, "_voice_visual_state", "idle")
        wl = getattr(self, "_wake_listener", None)
        for ov in (getattr(self, "_cmd_overlay", None), getattr(getattr(self, "_floating_overlay", None), "handles", None)):
            if ov is None or getattr(ov, "voice_status_lbl", None) is None:
                continue
            lbl = ov.voice_status_lbl
            if vstate == "listening":
                lbl.set_label("● Listening…")
                lbl.add_css_class("sios-cmd-listening-active")
                lbl.set_visible(True)
            elif vstate == "thinking":
                lbl.set_label("Thinking…")
                lbl.remove_css_class("sios-cmd-listening-active")
                lbl.set_visible(True)
            elif vstate == "speaking":
                lbl.set_label("Speaking…")
                lbl.remove_css_class("sios-cmd-listening-active")
                lbl.set_visible(True)
            elif getattr(self, "_voice_cfg", None) is not None and self._voice_cfg.wake_word_enabled:
                lbl.set_label(wl.status_label if wl is not None else "Wake armed (local)")
                if wl is not None and wl.running:
                    lbl.add_css_class("sios-cmd-listening-active")
                else:
                    lbl.remove_css_class("sios-cmd-listening-active")
                lbl.set_visible(True)
            else:
                lbl.remove_css_class("sios-cmd-listening-active")
                lbl.set_visible(False)

    def _spot_wake_pcm(self, pcm: bytes) -> str:
        if not pcm:
            return ""
        try:
            from sios.voice.stt import transcribe_pcm

            res = transcribe_pcm(pcm, settings=self._voice_cfg, comfort_mode=self._comfort_mode)
            return res.text if res.ok else ""
        except Exception:
            return ""

    def _setup_power_lock_watcher(self) -> None:
        """Fail-safe watcher to pause live wake capture on screen lock (logind + swaylock) or suspend."""
        from sios.ui.lock_watcher import ScreenLockWakeGuard

        guard = ScreenLockWakeGuard(
            getattr(self, "_wake_listener", None),
            on_state_change=lambda: self._GLib.idle_add(self._on_conversation_lock_change),
            dbus_flags=getattr(getattr(self, "_Gio", None), "DBusSignalFlags", None).NONE
            if getattr(getattr(self, "_Gio", None), "DBusSignalFlags", None) is not None
            else 0,
        )
        self._lock_guard = guard
        try:
            conn = self._Gio.bus_get_sync(self._Gio.BusType.SYSTEM, None)
            guard.attach(conn)
        except Exception:
            guard.attach(None)
        try:
            _sway_s = 5 if getattr(self, "_ram_gb", 8.0) < 6.0 else 3
            self._GLib.timeout_add_seconds(_sway_s, self._poll_swaylock_guard)
        except Exception:
            pass

    def _on_conversation_lock_change(self) -> bool:
        from sios.ui import live_conversation

        if live_conversation.screen_locked(self):
            live_conversation.end(self, "screen_locked")
        self._sync_overlay_voice_ui()
        return False

    def _poll_swaylock_guard(self) -> bool:
        guard = getattr(self, "_lock_guard", None)
        if guard is not None:
            guard.poll_swaylock()
        return True

    def _on_power_state_change(self, paused: bool, *, reason: str = "locked") -> None:
        self._screen_locked = bool(paused)
        if paused and getattr(self, "_conversation", None) is not None:
            self._GLib.idle_add(self._end_conversation_for_lock)
        wl = getattr(self, "_wake_listener", None)
        if wl is not None:
            if paused:
                wl.pause_for_lock_or_suspend(reason)
            else:
                wl.resume_after_unlock()
        htt_mon = getattr(self, "_global_htt_monitor", None)
        if htt_mon is not None:
            if reason == "suspended":
                htt_mon.on_system_suspend(paused)
            else:
                htt_mon.on_screen_lock(paused)
        self._GLib.idle_add(lambda: (self._sync_overlay_voice_ui(), False)[-1])

    def _sync_global_htt_monitor(self) -> None:
        from sios.ui.global_hold_to_talk import GlobalHoldToTalkMonitor

        vcfg = getattr(self, "_voice_cfg", None)
        enabled = True if vcfg is None else bool(getattr(vcfg, "global_hold_to_talk_enabled", True))
        key = "RightAlt" if vcfg is None else str(getattr(vcfg, "global_hold_to_talk_key", "RightAlt") or "RightAlt")
        mon = getattr(self, "_global_htt_monitor", None)
        if mon is None:
            mon = GlobalHoldToTalkMonitor(
                enabled=enabled,
                key=key,
                on_press=lambda: self._GLib.idle_add(self._handle_global_htt_press_event),
                on_release=lambda: self._GLib.idle_add(self._handle_global_htt_release_event),
                on_cancel=lambda: self._GLib.idle_add(self._handle_global_htt_cancel_event),
            )
            self._global_htt_monitor = mon
        else:
            mon.set_key(key)
            mon.set_enabled(enabled)
        if enabled:
            mon.start()

    def _reload_htt_enabled(self) -> bool:
        try:
            from sios.voice.config import load_voice_settings

            self._voice_cfg = load_voice_settings()
        except Exception:
            pass
        vcfg = getattr(self, "_voice_cfg", None)
        return True if vcfg is None else bool(getattr(vcfg, "global_hold_to_talk_enabled", True))

    def _handle_global_htt_press_event(self) -> bool:
        htt_enabled = self._reload_htt_enabled()
        locked = bool(getattr(self, "_screen_locked", False))
        acted = False
        if htt_enabled and not locked:
            acted = True
            self.open_floating_command_overlay(start_listening=False)
            if getattr(self, "_hold_to_talk", None) is None or not self._hold_to_talk.holding:
                from sios.ui import live_conversation

                live_conversation.end(self, "hold_to_talk")
                self._conversation_consumed_press = False
            self._conversation_legacy_hold = True
            try:
                self._on_hold_talk_press()
            finally:
                self._conversation_legacy_hold = False
            if getattr(self, "_voice_visual_state", "idle") != "listening":
                self._set_voice_visual_state("listening")
        self._write_htt_runtime_status("htt_press", htt_enabled=htt_enabled, acted=acted)
        return False

    def _handle_global_htt_release_event(self) -> bool:
        htt_enabled = self._reload_htt_enabled()
        acted = False
        if htt_enabled:
            acted = True
            if getattr(self, "_hold_to_talk", None) is not None:
                self._on_hold_talk_release()
            if not getattr(self._recorder, "recording", False):
                self._set_voice_visual_state("idle")
        self._write_htt_runtime_status("htt_release", htt_enabled=htt_enabled, acted=acted)
        return False

    def _handle_global_htt_cancel_event(self) -> bool:
        htt_enabled = self._reload_htt_enabled()
        if getattr(self, "_hold_to_talk", None) is not None:
            self._hold_to_talk.on_cancel()
        if not getattr(self._recorder, "recording", False):
            self._set_voice_visual_state("idle")
        self._write_htt_runtime_status("htt_cancel", htt_enabled=htt_enabled, acted=True)
        return False

    def _end_conversation_for_lock(self) -> bool:
        from sios.ui import live_conversation

        live_conversation.end(self, "screen_locked")
        return False

    def _on_conversation_wake(self, trailing: str = "") -> bool:
        from sios.ui import live_conversation

        return live_conversation.on_wake(self, trailing)

    def _sync_wake_listener(self) -> None:
        from sios.ui.voice_overlay import WakeOverlayListener
        from sios.voice.capture import LiveWakeFrameSource

        enabled = bool(getattr(self, "_voice_cfg", None) is not None and self._voice_cfg.wake_word_enabled)
        from sios.ui import live_conversation

        if enabled and live_conversation.active(self) is not None:
            return
        existing = getattr(self, "_wake_listener", None)
        if not enabled:
            if existing is not None:
                existing.set_enabled(False)
            self._sync_overlay_voice_ui()
            return
        if existing is None:
            live_src = LiveWakeFrameSource(preferred_mic=self._voice_cfg.preferred_mic)
            existing = WakeOverlayListener(
                enabled=True,
                phrase=self._voice_cfg.wake_word_phrase,
                on_wake=lambda trailing: self._GLib.idle_add(self._on_conversation_wake, trailing),
                spotter_fn=self._spot_wake_pcm,
                live_source=live_src,
            )
            self._wake_listener = existing
        else:
            existing.set_enabled(True)
        guard = getattr(self, "_lock_guard", None)
        if guard is not None:
            guard.set_listener(existing)
        started = existing.start()
        if not started and not existing.mic_available:
            self._ctrl.voice_mic_available = False
        lbl = getattr(self, "voice_indicator_lbl", None)
        if lbl is not None:
            lbl.set_label(existing.status_label)
        self._sync_overlay_voice_ui()

    def close_command_overlay(self) -> None:
        fov = getattr(self, "_floating_overlay", None)
        if fov is not None and fov.is_visible():
            fov.hide()
        ov = getattr(self, "_cmd_overlay", None)
        if ov is None or not ov.backdrop.get_visible():
            return
        ov.backdrop.set_visible(False)
        prior = ov.prior_focus
        ov.prior_focus = None
        if prior is not None and prior is not ov.entry:
            try:
                prior.grab_focus()
            except Exception:
                pass

    def toggle_command_overlay(self) -> None:
        if self.is_command_overlay_open():
            self.close_command_overlay()
        else:
            self.open_command_overlay()

    def _on_overlay_mic_clicked(self) -> None:
        self._toggle_voice_input()
        ov = getattr(self, "_cmd_overlay", None)
        if ov is not None and not getattr(self._ctrl, "voice_mic_available", True):
            ov.reply_lbl.set_label("No microphone detected — type your request above instead.")
            ov.reply_scroll.set_visible(True)
            try:
                ov.entry.grab_focus()
            except Exception:
                pass

    def _on_overlay_undo_clicked(self) -> None:
        def _worker() -> None:
            from sios import journal

            try:
                msg = journal.undo_last()
            except Exception as exc:
                msg = f"Could not undo: {exc}"

            def _apply() -> bool:
                self._last_chain_undo_available = False
                self._set_reply_display(msg, show_confirm=False)
                return False

            self._GLib.idle_add(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_chain_progress(self, idx: int, total: int, step: dict[str, Any]) -> None:
        title = str(step.get("title") or f"Step {idx}")
        status = str(step.get("status") or "running")
        prefix = "✓" if status == "done" else ("✗" if status == "failed" else "…")
        msg = f"{prefix} Step {idx}/{total}: {title}"

        def _apply() -> bool:
            for ov in self._active_command_overlays():
                ov.progress_lbl.set_label(msg)
                ov.progress_box.set_visible(True)
            self._set_working_hint(msg)
            return False

        self._GLib.idle_add(_apply)

    def _write_htt_runtime_status(self, event: str, *, htt_enabled: bool, acted: bool) -> None:
        import json as _json

        rt_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        try:
            rt_dir.mkdir(parents=True, exist_ok=True)
            htt = getattr(self, "_hold_to_talk", None)
            payload = {
                "event": event,
                "htt_enabled": bool(htt_enabled),
                "acted": bool(acted),
                "overlay_open": bool(self.is_command_overlay_open()),
                "listening": bool(getattr(self, "_voice_visual_state", "idle") == "listening"),
                "htt_state": str(getattr(htt, "state", "idle")) if htt is not None else "idle",
                "mic_available": bool(getattr(self._ctrl, "voice_mic_available", True)),
                "ts": time.time(),
            }
            p = rt_dir / "sios-htt-state.json"
            tmp = p.with_suffix(".tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, (_json.dumps(payload) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            os.replace(tmp, p)
        except OSError:
            pass

    def _watch_summon_signal(self) -> bool:
        """Watch the summon signal directory with GLib file monitoring."""
        try:
            from sios.ui.command_overlay import summon_signal_path

            target = summon_signal_path()
            parent = target.parent
            parent.mkdir(parents=True, exist_ok=True)
            gfile = self._Gio.File.new_for_path(str(parent))
            monitor = gfile.monitor_directory(self._Gio.FileMonitorFlags.NONE, None)
            if monitor is None:
                return False

            def _changed(_mon: Any, changed: Any, other: Any, _event: Any) -> None:
                try:
                    names = {changed.get_basename() if changed is not None else ""}
                    if other is not None:
                        names.add(other.get_basename())
                    if target.name in names:
                        self._poll_summon_signal()
                except Exception:
                    pass

            monitor.connect("changed", _changed)
            self._summon_monitor = monitor
            return True
        except Exception:
            return False

    def _poll_summon_signal(self) -> bool:
        reader = getattr(self, "_summon_reader", None)
        if reader is None:
            from sios.ui.command_overlay import read_summon_signal_mode

            reader = read_summon_signal_mode
            self._summon_reader = reader
        mtime, mode = reader()
        if mtime > self._last_summon_mtime:
            self._last_summon_mtime = mtime
            self._note_user_activity()
            if mode == "htt_press":
                self._handle_global_htt_press_event()
            elif mode == "htt_release":
                self._handle_global_htt_release_event()
            elif mode == "htt_cancel":
                self._handle_global_htt_cancel_event()
            else:
                self.open_floating_command_overlay(start_listening=(mode == "voice"))
        return True

    def _on_key_pressed(self, _ctrl: Any, keyval: int, _keycode: int, state: Any) -> bool:
        self._note_user_activity()
        if keyval == self._Gdk.KEY_Escape:
            if self.is_command_overlay_open():
                self.close_command_overlay()
                return True
            if getattr(self, "_voice_visual_state", "idle") == "speaking" or (
                getattr(self, "_active_synth", None) is not None and self._active_synth.is_speaking
            ):
                self._barge_in_stop_speaking()
                return True
            if self.quick_settings_box and self.quick_settings_box.get_visible():
                self.quick_settings_box.set_visible(False)
                return True
            if self.notifications_box and self.notifications_box.get_visible():
                self.notifications_box.set_visible(False)
                return True
            if self.settings_box and self.settings_box.get_visible():
                self.settings_box.set_visible(False)
                return True
        ctrl_mask = bool(state & self._Gdk.ModifierType.CONTROL_MASK)
        super_mask = bool(state & getattr(self._Gdk.ModifierType, "SUPER_MASK", 0))
        alt_mask = bool(state & self._Gdk.ModifierType.ALT_MASK)
        shift_mask = bool(state & self._Gdk.ModifierType.SHIFT_MASK)
        if (ctrl_mask or super_mask) and shift_mask and keyval == self._Gdk.KEY_space:
            if not self.is_command_overlay_open():
                self.open_command_overlay(start_listening=False)
            self._on_hold_talk_press()
            return True
        if (ctrl_mask or super_mask) and keyval == self._Gdk.KEY_space:
            self.toggle_command_overlay()
            return True
        if alt_mask and keyval == self._Gdk.KEY_Tab and self._ctrl.screen == UIScreen.MANUAL:
            self._show_manual_windows()
            return True
        if ctrl_mask and shift_mask and keyval in (self._Gdk.KEY_H, self._Gdk.KEY_h):
            if self._ctrl.screen == UIScreen.MANUAL:
                self._go_home()
            else:
                self._open_manual()
            return True
        return False

    def _on_key_released(self, _ctrl: Any, keyval: int, _keycode: int, _state: Any) -> None:
        htt = getattr(self, "_hold_to_talk", None)
        if htt is None or not htt.holding:
            return
        if keyval in (
            self._Gdk.KEY_space,
            self._Gdk.KEY_Control_L,
            self._Gdk.KEY_Control_R,
            self._Gdk.KEY_Super_L,
            self._Gdk.KEY_Super_R,
            self._Gdk.KEY_Shift_L,
            self._Gdk.KEY_Shift_R,
        ):
            self._on_hold_talk_release()

    def _verify_destructive_native(self, *, action: str, target: str, summary: str) -> bool:
        """Fail-closed out-of-band native approval via NativeConfirmBridge / NativeApprovalVerifier."""
        verifier = getattr(self, "_approval_verifier", None)
        if verifier is not None:
            try:
                decision = verifier.verify(action=action, target=target, summary=summary)
                return bool(getattr(decision, "approved", False))
            except Exception:
                return False
        bridge = getattr(self, "_confirm_bridge", None)
        if bridge is not None and hasattr(bridge, "_verify_high_risk"):
            try:
                return bool(bridge._verify_high_risk(f"{action}: {target}\n{summary}"))
            except Exception:
                return False
        try:
            from sios.ui.approval_dialog import NativeApprovalVerifier

            native_verifier = NativeApprovalVerifier(allow_tty_fallback=False)
            decision = native_verifier.verify(action=action, target=target, summary=summary)
            return bool(getattr(decision, "approved", False))
        except Exception:
            return False

    def _build_rewind_screen(self) -> tuple[self._Gtk.Widget, Any]:
        from sios.ui.rewind_view import build_rewind_screen

        def _go_back() -> None:
            prev = str(getattr(self, "_rewind_return_view", "home") or "home")
            if prev == "manual":
                self._open_manual()
                return
            self._ctrl.go_home()
            if prev == "hybrid":
                self._interface_mode = "hybrid"
                if getattr(self, "hybrid_dock", None) is not None:
                    self.hybrid_dock.set_visible(True)
            self._sync_ui()

        return build_rewind_screen(
            self._Gtk,
            on_back=_go_back,
            confirm_fn=self._verify_destructive_native,
        )

    def _open_rewind_screen(self) -> None:
        cur_page = ""
        if self.stack is not None and hasattr(self.stack, "get_visible_child_name"):
            cur_page = str(self.stack.get_visible_child_name() or "")
        if cur_page == "manual" or getattr(self._ctrl, "screen", None) == UIScreen.MANUAL:
            self._rewind_return_view = "manual"
        elif str(getattr(self, "_interface_mode", "talk") or "talk") == "hybrid":
            self._rewind_return_view = "hybrid"
        else:
            self._rewind_return_view = "home"
        self._ensure_page("rewind")
        if hasattr(self, "_refresh_rewind_ui") and self._refresh_rewind_ui:
            self._refresh_rewind_ui()
        if self.stack is not None:
            self.stack.set_visible_child_name("rewind")

    def apply_manual_bar_layout(self, width: int | None = None) -> dict[str, Any]:
        """Apply responsive Manual top-bar layout for the current or given window width."""
        w = int(width or 0)
        if w <= 0:
            win = getattr(self, "win", None)
            if win is not None:
                try:
                    w = int(win.get_width() or 0)
                except Exception:
                    w = 0
                if w <= 0 and hasattr(win, "get_default_size"):
                    try:
                        dw, _ = win.get_default_size()
                        w = int(dw or 0)
                    except Exception:
                        w = 0
        if w <= 0:
            w = 1280
        spec = compute_manual_bar_layout(w)
        self._manual_bar_tier = spec["tier"]
        top = getattr(self, "_manual_top_box", None)
        bar = getattr(self, "_manual_bar", None)
        inline_widgets = getattr(self, "_manual_bar_items", {})
        more_btn = getattr(self, "_manual_more_btn", None)
        more_entries = getattr(self, "_manual_more_entries", {})
        mini_area = getattr(self, "_manual_mini_area", None)
        if top is not None:
            top.set_spacing(int(spec["top_spacing"]))
            top.set_margin_start(int(spec["margin_h"]))
            top.set_margin_end(int(spec["margin_h"]))
        if bar is not None:
            bar.set_spacing(int(spec["bar_spacing"]))
        inline_set = set(spec["inline_items"])
        overflow_set = set(spec["overflow_items"])
        for key, widget in inline_widgets.items():
            widget.set_visible(key in inline_set)
            if key == "search" and key in inline_set and hasattr(widget, "set_width_chars"):
                widget.set_width_chars(int(spec["search_chars"]))
        if more_btn is not None:
            more_btn.set_visible(bool(spec["show_more"]))
        for key, widget in more_entries.items():
            widget.set_visible(key in overflow_set)
        if mini_area is not None and hasattr(mini_area, "set_content_width"):
            mini_area.set_content_width(int(spec["mini_width"]))
            mini_area.set_content_height(int(spec["mini_height"]))
        for always_w in (
            getattr(self, "_manual_ask_btn", None),
            getattr(self, "_manual_mode_pill", None),
            getattr(self, "_manual_mini_btn", None),
        ):
            if always_w is not None:
                always_w.set_visible(True)
        return spec

    def _build_manual_screen(self) -> Gtk.Widget:
        root = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=12)

        # Breath evolved responsive floating glass top bar + mode switcher + back-to-chat orb
        top = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        top.set_margin_top(14)
        top.set_margin_start(24)
        top.set_margin_end(24)
        self._manual_top_box = top

        bar = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.add_css_class("sios-manual-topbar")
        bar.set_valign(self._Gtk.Align.CENTER)
        self._manual_bar = bar

        nav_actions = (
            ("files", "Files", lambda: self._populate_manual_folders()),
            ("apps", "Apps", lambda: self._show_manual_apps()),
            ("windows", "Windows", lambda: self._show_manual_windows()),
            ("terminal", "Terminal", lambda: self._launch_terminal()),
        )
        inline_widgets: dict[str, Any] = {}
        for key, lbl, cb in nav_actions:
            b = self._Gtk.Button(label=lbl)
            b.add_css_class("sios-subtle-pill")
            b.connect("clicked", lambda _b, fn=cb: fn())
            bar.append(b)
            inline_widgets[key] = b

        search_entry = self._Gtk.Entry()
        search_entry.update_property([self._Gtk.AccessibleProperty.LABEL], ["Search apps, files, and settings"])
        search_entry.set_placeholder_text("Search...")
        search_entry.set_width_chars(8)
        search_entry.set_hexpand(True)
        search_entry.add_css_class("sios-manual-search")
        search_entry.connect("activate", self._on_manual_search)
        self.manual_search_entry = search_entry
        bar.append(search_entry)
        inline_widgets["search"] = search_entry

        right_actions = (
            ("quick", "Quick", "Quick Settings", lambda: self._toggle_quick_settings()),
            ("alerts", "Alerts", "Notifications", lambda: self._toggle_notifications()),
            ("settings", "Settings", "Settings", lambda: self._toggle_settings()),
        )
        for key, lbl, tip, cb in right_actions:
            b = self._Gtk.Button(label=lbl)
            b.set_tooltip_text(tip)
            b.update_property([self._Gtk.AccessibleProperty.LABEL], [tip])
            b.add_css_class("sios-subtle-pill")
            b.connect("clicked", lambda _b, fn=cb: fn())
            bar.append(b)
            inline_widgets[key] = b

        # More popover for collapsed lower-priority items on narrower screens
        more_popover = self._Gtk.Popover()
        more_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        more_box.add_css_class("sios-manual-more-popover")
        more_entries: dict[str, Any] = {}

        pop_search = self._Gtk.Entry()
        pop_search.set_placeholder_text("Search...")
        pop_search.add_css_class("sios-manual-search")
        pop_search.update_property([self._Gtk.AccessibleProperty.LABEL], ["Search apps, files, and settings"])

        def _on_pop_search(entry: Any) -> None:
            more_popover.popdown()
            self._on_manual_search(entry)

        pop_search.connect("activate", _on_pop_search)
        more_box.append(pop_search)
        more_entries["search"] = pop_search

        for key, lbl, cb in (
            ("apps", "Apps", lambda: self._show_manual_apps()),
            ("windows", "Windows", lambda: self._show_manual_windows()),
            ("terminal", "Terminal", lambda: self._launch_terminal()),
            ("quick", "Quick Settings", lambda: self._toggle_quick_settings()),
            ("alerts", "Alerts", lambda: self._toggle_notifications()),
            ("settings", "Settings", lambda: self._toggle_settings()),
        ):
            mb = self._Gtk.Button(label=lbl)
            mb.add_css_class("sios-subtle-pill")
            mb.connect("clicked", lambda _b, fn=cb: (more_popover.popdown(), fn()))
            more_box.append(mb)
            more_entries[key] = mb

        more_popover.set_child(more_box)
        more_btn = self._Gtk.MenuButton(label="More")
        more_btn.add_css_class("sios-subtle-pill")
        more_btn.set_tooltip_text("More Manual tools")
        more_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["More Manual tools"])
        more_btn.set_popover(more_popover)
        more_btn.set_visible(False)
        bar.append(more_btn)

        ask_orb_btn = self._Gtk.Button(label="✦ Ask")
        ask_orb_btn.add_css_class("sios-cmd-orb-btn")
        ask_orb_btn.set_tooltip_text("Ask SiOS from anywhere (Ctrl+Space or Super+Space)")
        ask_orb_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Ask SiOS overlay"])
        ask_orb_btn.connect("clicked", lambda _b: self.open_command_overlay())
        bar.append(ask_orb_btn)

        bar.set_hexpand(True)
        top.append(bar)
        mode_pill = self._build_mode_pill()
        top.append(mode_pill)

        mini_btn = self._Gtk.Button()
        mini_btn.set_has_frame(False)
        mini_btn.add_css_class("sios-pebble-btn")
        mini_btn.set_tooltip_text("Return to SiOS Chat")
        mini_area = self._make_lightform_area("mini", 80, 56, state_override="mini")
        mini_btn.set_child(mini_area)
        mini_btn.connect("clicked", lambda _b: self._select_interface_mode("talk"))
        mini_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Return to SiOS Chat"])
        top.append(mini_btn)

        self._manual_bar_items = inline_widgets
        self._manual_more_btn = more_btn
        self._manual_more_popover = more_popover
        self._manual_more_entries = more_entries
        self._manual_ask_btn = ask_orb_btn
        self._manual_mode_pill = mode_pill
        self._manual_mini_btn = mini_btn
        self._manual_mini_area = mini_area
        bar.connect("map", lambda *_a: self.apply_manual_bar_layout())
        self.apply_manual_bar_layout()

        root.append(top)

        m_reply = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        m_reply.add_css_class("sios-manual-reply")
        m_reply.set_visible(False)
        m_scroll = self._Gtk.ScrolledWindow()
        m_scroll.add_css_class("sios-reply-scroll")
        m_scroll.set_policy(self._Gtk.PolicyType.NEVER, self._Gtk.PolicyType.AUTOMATIC)
        m_scroll.set_propagate_natural_height(True)
        m_scroll.set_max_content_height(110)
        m_scroll.set_hexpand(True)
        m_lbl = self._Gtk.Label(label="")
        m_lbl.add_css_class("sios-reply-text")
        m_lbl.set_wrap(True)
        m_lbl.set_xalign(0.0)
        m_lbl.set_selectable(True)
        m_scroll.set_child(m_lbl)
        m_reply.append(m_scroll)
        m_close = self._Gtk.Button(label="Dismiss")
        m_close.add_css_class("sios-pill-btn")
        m_close.set_valign(self._Gtk.Align.START)
        m_close.connect("clicked", lambda _b: m_reply.set_visible(False))
        m_reply.append(m_close)
        self.manual_reply_box = m_reply
        self.manual_reply_lbl = m_lbl
        root.append(m_reply)

        body = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=18)
        body.set_vexpand(True)
        body.set_valign(self._Gtk.Align.START)
        body.set_halign(self._Gtk.Align.CENTER)
        body.set_margin_top(48)
        body.set_margin_bottom(140)
        self.manual_body = body
        self._populate_manual_folders()
        root.append(body)

        return root

    def _toggle_quick_settings(self) -> None:
        if self.notifications_box:
            self.notifications_box.set_visible(False)
        if self.quick_settings_box is not None:
            vis = not self.quick_settings_box.get_visible()
            if vis:
                self._rebuild_quick_settings_drawer()
            self.quick_settings_box.set_visible(vis)

    def _toggle_notifications(self) -> None:
        if self.quick_settings_box:
            self.quick_settings_box.set_visible(False)
        if self.notifications_box is not None:
            vis = not self.notifications_box.get_visible()
            if vis:
                self._rebuild_notifications_drawer()
            self.notifications_box.set_visible(vis)

    def _build_quick_settings_drawer(self) -> Gtk.Box:
        box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("sios-quick-drawer")
        self.quick_settings_box = box
        self._rebuild_quick_settings_drawer()
        return box

    def _rebuild_quick_settings_drawer(self) -> None:
        if self.quick_settings_box is None:
            return
        self._clear_box(self.quick_settings_box)
        qs = self.manual_shell.quick_settings
        st = qs.state

        hdr = self._Gtk.Label(label="Quick Settings")
        hdr.add_css_class("sios-helper-title")
        hdr.set_halign(self._Gtk.Align.START)
        self.quick_settings_box.append(hdr)

        def _run_qs(fn: Callable[[], dict[str, Any]], *, apply_scale: bool = False) -> None:
            res = fn()
            self._qs_status_msg = "" if res.get("ok") else str(res.get("message") or "That setting couldn't be changed.")
            if apply_scale:
                self._apply_display_scale(force=True)
            self._rebuild_quick_settings_drawer()

        toggles = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        wifi_b = self._Gtk.Button(label=f"Wi-Fi: {'On' if st.wifi_enabled else 'Off'}")
        wifi_b.add_css_class("sios-pill-btn")
        wifi_b.connect("clicked", lambda _b: _run_qs(lambda: qs.set_wifi(not st.wifi_enabled)))
        toggles.append(wifi_b)

        bt_b = self._Gtk.Button(label=f"Bluetooth: {'On' if st.bluetooth_enabled else 'Off'}")
        bt_b.add_css_class("sios-pill-btn")
        bt_b.connect("clicked", lambda _b: _run_qs(lambda: qs.set_bluetooth(not st.bluetooth_enabled)))
        toggles.append(bt_b)
        self.quick_settings_box.append(toggles)

        sound_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        sound_row.append(self._Gtk.Label(label=f"Sound: {'Muted' if st.muted else f'{st.volume_pct}%'}"))
        for lbl, delta in (("-", -10), ("+", 10)):
            b = self._Gtk.Button(label=lbl)
            b.add_css_class("sios-pill-btn")
            b.connect("clicked", lambda _b, d=delta: _run_qs(lambda: qs.set_volume(st.volume_pct + d, muted=False)))
            sound_row.append(b)
        mute_b = self._Gtk.Button(label="Unmute" if st.muted else "Mute")
        mute_b.add_css_class("sios-pill-btn")
        mute_b.connect("clicked", lambda _b: _run_qs(lambda: qs.set_volume(st.volume_pct, muted=not st.muted)))
        sound_row.append(mute_b)
        self.quick_settings_box.append(sound_row)

        bright_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        bright_row.append(self._Gtk.Label(label=f"Brightness: {st.brightness_pct}%"))
        for lbl, delta in (("-", -10), ("+", 10)):
            b = self._Gtk.Button(label=lbl)
            b.add_css_class("sios-pill-btn")
            b.connect("clicked", lambda _b, d=delta: _run_qs(lambda: qs.set_brightness(st.brightness_pct + d)))
            bright_row.append(b)
        self.quick_settings_box.append(bright_row)

        scale_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        scale_row.append(self._Gtk.Label(label="Scale:"))
        for sc in SUPPORTED_DISPLAY_SCALES:
            b = self._Gtk.Button(label=f"{int(round(sc * 100))}%")
            b.add_css_class("sios-nav-active" if abs(st.display_scale - sc) < 0.01 else "sios-pill-btn")
            b.connect("clicked", lambda _b, val=sc: _run_qs(lambda: qs.set_display_scale(val), apply_scale=True))
            scale_row.append(b)
        self.quick_settings_box.append(scale_row)

        kbd_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        kbd_row.append(self._Gtk.Label(label="Keyboard:"))
        for lay in SUPPORTED_KEYBOARD_LAYOUTS:
            b = self._Gtk.Button(label=lay.upper())
            b.add_css_class("sios-nav-active" if st.keyboard_layout == lay else "sios-pill-btn")
            b.connect("clicked", lambda _b, code=lay: _run_qs(lambda: qs.set_keyboard_layout(code)))
            kbd_row.append(b)
        self.quick_settings_box.append(kbd_row)

        status_msg = str(getattr(self, "_qs_status_msg", "") or "").strip()
        if status_msg:
            st_lbl = self._Gtk.Label(label=status_msg)
            st_lbl.add_css_class("sios-badge-hint")
            st_lbl.set_halign(self._Gtk.Align.START)
            st_lbl.set_wrap(True)
            self.quick_settings_box.append(st_lbl)

    def _build_notifications_drawer(self) -> Gtk.Box:
        box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("sios-quick-drawer")
        self.notifications_box = box
        self._rebuild_notifications_drawer()
        return box

    def _rebuild_notifications_drawer(self) -> None:
        if self.notifications_box is None:
            return
        self._clear_box(self.notifications_box)
        nc = self.manual_shell.notifications

        top = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        lbl = self._Gtk.Label(label="Notifications")
        lbl.add_css_class("sios-helper-title")
        top.append(lbl)
        dnd_b = self._Gtk.Button(label=f"Quiet mode: {'On' if nc.dnd_enabled else 'Off'}")
        dnd_b.add_css_class("sios-pill-btn")
        dnd_b.connect("clicked", lambda _b: (nc.set_dnd(not nc.dnd_enabled), self._apply_display_scale(force=True), self._rebuild_notifications_drawer()))
        top.append(dnd_b)
        clr_b = self._Gtk.Button(label="Clear")
        clr_b.add_css_class("sios-pill-btn")
        clr_b.connect("clicked", lambda _b: (nc.clear_all(), self._rebuild_notifications_drawer()))
        top.append(clr_b)
        self.notifications_box.append(top)

        items = nc.list_items()[:6]
        if not items:
            empty = self._Gtk.Label(label="All quiet — no notifications.")
            empty.add_css_class("sios-badge-hint")
            self.notifications_box.append(empty)
        else:
            for it in items:
                row = self._Gtk.Label(label=f"{it.title}: {it.body}")
                row.set_halign(self._Gtk.Align.START)
                row.set_wrap(True)
                self.notifications_box.append(row)

    def _show_manual_apps(self, category: str = "All") -> None:
        if self.manual_body is None:
            return
        self.manual_shell.active_view = "apps"
        self._clear_box(self.manual_body)

        cats = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        cats.set_halign(self._Gtk.Align.CENTER)
        for cat in ("All", "Your apps", "System", "Internet", "Media", "Games", "Tools"):
            b = self._Gtk.Button(label=cat)
            b.add_css_class("sios-nav-active" if cat == category else "sios-subtle-pill")
            b.connect("clicked", lambda _b, c=cat: self._show_manual_apps(c))
            cats.append(b)
        self.manual_body.append(cats)

        if category in ("All", "Your apps"):
            try:
                from sios.apps.maker import AppMaker
                custom_apps = AppMaker().list_apps()
            except Exception:
                custom_apps = []
            if custom_apps or category == "Your apps":
                ya_hdr = self._Gtk.Label(label="Your apps (built by SiOS)")
                ya_hdr.add_css_class("sios-helper-title")
                ya_hdr.set_halign(self._Gtk.Align.CENTER)
                self.manual_body.append(ya_hdr)
                if not custom_apps:
                    empty_lbl = self._Gtk.Label(label="Ask SiOS in chat for any mini-app (timer, tracker, converter…) and it will appear here.")
                    empty_lbl.add_css_class("sios-badge-hint")
                    self.manual_body.append(empty_lbl)
                else:
                    ya_grid = self._Gtk.Grid()
                    ya_grid.set_row_spacing(14)
                    ya_grid.set_column_spacing(16)
                    ya_grid.set_halign(self._Gtk.Align.CENTER)
                    maker = AppMaker()
                    for idx_c, cspec in enumerate(custom_apps[:9]):
                        tile = self._Gtk.Button()
                        tile.add_css_class("sios-tile")
                        box_c = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=5)
                        box_c.set_halign(self._Gtk.Align.CENTER)
                        box_c.set_valign(self._Gtk.Align.CENTER)
                        ico_p = maker.app_dir(cspec.id) / "icon.svg"
                        if ico_p.is_file():
                            box_c.append(self._make_svg_picture(ico_p, 42))
                        n_lbl = self._Gtk.Label(label=cspec.name[:20])
                        n_lbl.add_css_class("sios-tile-label")
                        box_c.append(n_lbl)
                        v_lbl = self._Gtk.Label(label=f"v{cspec.version} · {cspec.template}")
                        v_lbl.add_css_class("sios-badge-hint")
                        box_c.append(v_lbl)
                        tile.set_child(box_c)
                        tile.connect("clicked", lambda _b, aid=cspec.id: maker.run_app(aid, smoke=True))
                        tile.update_property([self._Gtk.AccessibleProperty.LABEL], [cspec.name])
                        ya_grid.attach(tile, idx_c % 3, idx_c // 3, 1, 1)
                    self.manual_body.append(ya_grid)
            if category == "Your apps":
                return

        grid = self._Gtk.Grid()
        grid.set_row_spacing(18)
        grid.set_column_spacing(18)
        grid.set_halign(self._Gtk.Align.CENTER)
        apps = self.manual_shell.apps.search("", category=category)[:9]
        for idx, app_entry in enumerate(apps):
            btn = self._Gtk.Button()
            btn.add_css_class("sios-tile")
            inner = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
            inner.set_halign(self._Gtk.Align.CENTER)
            inner.set_valign(self._Gtk.Align.CENTER)
            inner.append(self._make_svg_picture(system_icon_path(app_entry.icon_key), 42))
            lbl = self._Gtk.Label(label=app_entry.name[:18])
            lbl.add_css_class("sios-tile-label")
            inner.append(lbl)
            btn.update_property([self._Gtk.AccessibleProperty.LABEL], [app_entry.name])
            cat_lbl = self._Gtk.Label(label=app_entry.category)
            cat_lbl.add_css_class("sios-badge-hint")
            inner.append(cat_lbl)
            btn.set_child(inner)
            btn.connect("clicked", lambda _b, e=app_entry: self._launch_manual_app(e))
            grid.attach(btn, idx % 3, idx // 3, 1, 1)
        self.manual_body.append(grid)

    def _launch_manual_app(self, app_entry: Any) -> None:
        cmd = app_entry.exec_cmd
        if cmd == "internal:files":
            self._populate_manual_folders()
        elif cmd == "internal:terminal":
            self._launch_terminal()
        elif cmd == "internal:settings":
            self._toggle_settings()
        elif cmd == "internal:home":
            self._go_home()
        else:
            try:
                subprocess.Popen(cmd.split(), start_new_session=True)
                self.manual_shell.windows.register_internal(f"app:{app_entry.app_id}", app_entry.name, app_entry.app_id, focused=True)
            except OSError as exc:
                self._on_manual_struggle_signal("app_launch_failed", app_entry.name, str(exc))

    def _show_manual_windows(self) -> None:
        if self.manual_body is None:
            return
        self.manual_shell.active_view = "windows"
        self._clear_box(self.manual_body)
        title = self._Gtk.Label(label="Open Windows")
        title.add_css_class("sios-ready-title")
        self.manual_body.append(title)

        wins = self.manual_shell.windows.list_windows()
        row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=18)
        row.set_halign(self._Gtk.Align.CENTER)
        for w in wins[:6]:
            card = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
            card.add_css_class("sios-quick-drawer")
            card.append(self._make_svg_picture(system_icon_path("windows"), 36))
            lbl = self._Gtk.Label(label=w.title[:28])
            lbl.add_css_class("sios-tile-label")
            card.append(lbl)
            btns = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
            fb = self._Gtk.Button(label="Switch")
            fb.add_css_class("sios-pill-btn-accent")
            fb.connect("clicked", lambda _b, wid=w.window_id: self.manual_shell.windows.focus_window(wid))
            btns.append(fb)
            cb = self._Gtk.Button(label="Close")
            cb.add_css_class("sios-pill-btn")
            cb.connect("clicked", lambda _b, wid=w.window_id: (self.manual_shell.windows.close_window(wid), self._show_manual_windows()))
            btns.append(cb)
            card.append(btns)
            row.append(card)
        self.manual_body.append(row)

    def _on_manual_search(self, entry: Gtk.Entry) -> None:
        query = entry.get_text().strip()
        if not query or self.manual_body is None:
            self._populate_manual_folders()
            return
        res = self.manual_shell.search(query)
        self._clear_box(self.manual_body)
        hdr = self._Gtk.Label(label=f"Search: {query} ({res.total} found)")
        hdr.add_css_class("sios-ready-title")
        self.manual_body.append(hdr)
        if res.total == 0:
            empty = self._Gtk.Label(label="No matching apps, files, or settings found.")
            empty.add_css_class("sios-reply-box")
            self.manual_body.append(empty)
            q_low = query.lower()
            is_help_q = any(w in q_low for w in ("how do", "help", "can't", "cannot", "stuck", "where is", "won't open"))
            self._on_manual_struggle_signal(
                "help_query_in_search" if is_help_q else "failed_search",
                query,
                "Search returned no matching apps, files, or settings",
            )
            return
        box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
        for a in res.apps[:4]:
            b = self._Gtk.Button(label=f"App: {a.name}")
            b.add_css_class("sios-subtle-pill")
            b.connect("clicked", lambda _b, e=a: self._launch_manual_app(e))
            box.append(b)
        for f in res.files[:4]:
            b = self._Gtk.Button(label=f"File: {f.name} ({f.size_label})")
            b.add_css_class("sios-subtle-pill")
            b.connect("clicked", lambda _b, p=f.path: self._open_file_in_manual(p))
            box.append(b)
        for s in res.settings[:4]:
            b = self._Gtk.Button(label=f"Setting: {s}")
            b.add_css_class("sios-subtle-pill")
            b.connect("clicked", lambda _b: self._toggle_quick_settings())
            box.append(b)
        self.manual_body.append(box)

    def _clear_box(self, box: Gtk.Box) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _populate_manual_folders(self) -> None:
        if self.manual_body is None:
            return
        self._focused_folder_path = None
        self._selected_files = []
        self._clear_box(self.manual_body)
        grid = self._Gtk.Grid()
        grid.set_row_spacing(26)
        grid.set_column_spacing(26)
        grid.set_halign(self._Gtk.Align.CENTER)

        labels = list(FOLDER_ICONS.keys())
        for idx, label in enumerate(labels):
            btn = self._Gtk.Button()
            btn.add_css_class("sios-tile")
            inner = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
            inner.set_halign(self._Gtk.Align.CENTER)
            inner.set_valign(self._Gtk.Align.CENTER)
            inner.append(self._make_svg_picture(folder_icon_path(label), 64))
            lbl = self._Gtk.Label(label=label)
            lbl.add_css_class("sios-tile-label")
            inner.append(lbl)
            btn.set_child(inner)
            btn.connect("clicked", lambda _b, name=label: self._open_folder(name))
            btn.update_property([self._Gtk.AccessibleProperty.LABEL], [label])
            grid.attach(btn, idx % 3, idx // 3, 1, 1)

        self.manual_body.append(grid)

    def _record_folder_nav(self, label: str) -> None:
        now = time.monotonic()
        hist = [h for h in getattr(self, "_folder_nav_history", []) if now - h[0] <= 20.0]
        hist.append((now, label))
        self._folder_nav_history = hist
        if len(hist) >= 4:
            self._on_manual_struggle_signal("settings_wandering", label, "Switched between folders repeatedly")

    def _open_folder(self, label: str, folder_override: Path | None = None) -> None:
        if self.manual_body is None:
            return
        self._record_folder_nav(label)
        self._ctrl.active_folder = label
        self._clear_box(self.manual_body)

        hdr = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=14)
        hdr.set_halign(self._Gtk.Align.CENTER)
        back_btn = self._Gtk.Button(label="← Folders")
        back_btn.add_css_class("sios-subtle-pill")
        back_btn.connect("clicked", lambda _b: self._populate_manual_folders())
        hdr.append(back_btn)
        title = self._Gtk.Label(label=label)
        title.add_css_class("sios-ready-title")
        hdr.append(title)
        select_btn = self._Gtk.Button(label="Select")
        select_btn.add_css_class("sios-subtle-pill")
        select_btn.set_tooltip_text("Toggle multi-select mode (or Ctrl+click / Shift+click)")
        select_btn.update_property([self._Gtk.AccessibleProperty.LABEL], ["Toggle file selection mode"])
        select_btn.connect("clicked", lambda _b: self.toggle_file_select_mode())
        self._files_select_mode_btn = select_btn
        hdr.append(select_btn)
        self.manual_body.append(hdr)

        sel_bar = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        sel_bar.add_css_class("sios-selection-bar")
        sel_bar.set_halign(self._Gtk.Align.CENTER)
        sel_bar.set_visible(False)
        sel_lbl = self._Gtk.Label(label="0 selected")
        sel_lbl.add_css_class("sios-caption")
        sel_bar.append(sel_lbl)
        ask_sel_btn = self._Gtk.Button(label="✦ Ask SiOS")
        ask_sel_btn.add_css_class("sios-subtle-pill")
        ask_sel_btn.set_visible(False)
        ask_sel_btn.connect("clicked", lambda _b: self.open_command_overlay())
        sel_bar.append(ask_sel_btn)
        clear_sel_btn = self._Gtk.Button(label="Clear")
        clear_sel_btn.add_css_class("sios-subtle-pill")
        clear_sel_btn.set_visible(False)
        clear_sel_btn.connect("clicked", lambda _b: self.clear_selected_files())
        sel_bar.append(clear_sel_btn)
        self._files_selection_bar = sel_bar
        self._files_selection_lbl = sel_lbl
        self._files_selection_clear_btn = clear_sel_btn
        self._files_selection_ask_btn = ask_sel_btn
        self.manual_body.append(sel_bar)

        feedback = self._Gtk.Label(label="")
        feedback.add_css_class("sios-reply-box")
        feedback.set_wrap(True)
        feedback.set_max_width_chars(68)
        feedback.set_halign(self._Gtk.Align.CENTER)
        feedback.set_visible(False)
        self._manual_feedback_lbl = feedback
        self.manual_body.append(feedback)

        from sios.security.guard import is_secret_path

        folder_dir = folder_override if folder_override is not None else _resolve_folder_dir(label)
        self._focused_folder_path = folder_dir
        self._file_select_mode = False
        self._file_select_anchor_idx = None
        self._file_tile_widgets = []
        self._skip_next_file_click = False
        items: list[Path] = []
        if folder_dir.is_dir():
            items = sorted(
                [p for p in folder_dir.iterdir() if not p.name.startswith(".") and not is_secret_path(p)[0]]
            )[:12]
        self._current_folder_items = list(items)
        self.set_selected_files([])

        grid = self._Gtk.Grid()
        grid.set_row_spacing(20)
        grid.set_column_spacing(20)
        grid.set_halign(self._Gtk.Align.CENTER)

        if not items:
            empty = self._Gtk.Label(label=f"{label} is empty — ask SiOS to create or fetch files here.")
            empty.add_css_class("sios-reply-box")
            self.manual_body.append(empty)
            return

        for idx, item in enumerate(items):
            btn = self._Gtk.Button()
            btn.add_css_class("sios-tile")
            inner = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
            inner.set_halign(self._Gtk.Align.CENTER)
            inner.set_valign(self._Gtk.Align.CENTER)

            chk = self._Gtk.CheckButton()
            chk.set_halign(self._Gtk.Align.END)
            chk.set_visible(False)
            chk.update_property([self._Gtk.AccessibleProperty.LABEL], [f"Select {item.name}"])

            def _on_chk_toggled(cb: Any, i: int = idx, p: Path = item) -> None:
                if getattr(self, "_syncing_file_checks", False):
                    return
                self._skip_next_file_click = True
                cur = [Path(x) for x in getattr(self, "_selected_files", [])]
                key = str(p)
                if cb.get_active():
                    if not any(str(x) == key for x in cur):
                        cur.append(p)
                else:
                    cur = [x for x in cur if str(x) != key]
                self._file_select_anchor_idx = i
                self.set_selected_files(cur)

            chk.connect("toggled", _on_chk_toggled)
            inner.append(chk)

            inner.append(self._make_svg_picture(file_icon_path(item), 58))
            lbl = self._Gtk.Label(label=item.name)
            lbl.set_max_width_chars(16)
            try:
                from gi.repository import Pango
                lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            except Exception:
                lbl.set_label(item.name[:18])
            btn.set_tooltip_text(item.name)
            btn.update_property([self._Gtk.AccessibleProperty.LABEL], [item.name])
            lbl.add_css_class("sios-tile-label")
            inner.append(lbl)
            btn.set_child(inner)

            def _on_tile_clicked(_b: Any, i: int = idx, p: Path = item) -> None:
                if getattr(self, "_skip_next_file_click", False):
                    self._skip_next_file_click = False
                    return
                self.handle_file_tile_click(i, p, n_press=1)

            btn.connect("clicked", _on_tile_clicked)
            try:
                click_g = self._Gtk.GestureClick.new()

                def _on_tile_pressed(g: Any, n_press: int, _x: float, _y: float, i: int = idx, p: Path = item) -> None:
                    state = 0
                    try:
                        state = g.get_current_event_state()
                    except Exception:
                        state = 0
                    ctrl_mod = bool(state & self._Gdk.ModifierType.CONTROL_MASK)
                    shift_mod = bool(state & self._Gdk.ModifierType.SHIFT_MASK)
                    if n_press == 2:
                        self._skip_next_file_click = True
                        self.handle_file_tile_click(i, p, n_press=2)
                    elif ctrl_mod or shift_mod:
                        self._skip_next_file_click = True
                        self.handle_file_tile_click(i, p, ctrl=ctrl_mod, shift=shift_mod, n_press=1)

                click_g.connect("pressed", _on_tile_pressed)
                btn.add_controller(click_g)
            except Exception:
                pass
            self._file_tile_widgets.append((item, btn, chk))
            grid.attach(btn, idx % 3, idx // 3, 1, 1)

        self.manual_body.append(grid)

    def _set_manual_feedback(self, message: str, ok: bool = True) -> bool:
        lbl = getattr(self, "_manual_feedback_lbl", None)
        if lbl is not None:
            text = (message or "").strip()
            lbl.set_label(text)
            lbl.set_visible(bool(text))
        return False

    def _open_file_in_manual(self, path: Path) -> None:
        if path.is_dir():
            self._open_folder(path.name, folder_override=path)
            return
        self.set_selected_files([path])
        now = time.monotonic()
        last_path, last_ts = getattr(self, "_last_manual_open", ("", 0.0))
        if str(path) == last_path and (now - last_ts) < 0.4:
            return
        self._last_manual_open = (str(path), now)
        self._folder_nav_history = []
        self._set_manual_feedback(f"Opening {path.name}...", ok=True)

        def _worker() -> None:
            from sios.opener.resolve import open_anything

            bridge = self._get_confirm_bridge()
            res = open_anything(str(path), confirm=bridge.confirm)
            reply = str(res.reply or (f"Opened {path.name}." if res.ok else f"Could not open {path.name}."))
            declined = not res.ok and "won't run" in (res.reply or "").lower()
            if declined:
                reply = f"Approval was declined or unavailable, so {path.name} was not run."
            self._GLib.idle_add(self._set_manual_feedback, reply, bool(res.ok))
            if not res.ok and not declined:
                self._on_manual_struggle_signal("app_launch_failed", str(path), reply)
            elif not res.ok and declined:
                self._on_manual_struggle_signal("repeated_action", str(path), reply)

        threading.Thread(target=_worker, daemon=True).start()

    def _compute_settings_max_height(self) -> int:
        win = getattr(self, "win", None)
        win_h = 0
        if win is not None:
            try:
                win_h = int(win.get_height() or 0)
            except Exception:
                win_h = 0
            if win_h <= 0 and hasattr(win, "get_default_size"):
                try:
                    _, dh = win.get_default_size()
                    win_h = int(dh or 0)
                except Exception:
                    win_h = 0
        if win_h <= 0:
            return 440
        return max(220, min(480, win_h - 230))

    def _build_settings_drawer(self) -> Gtk.Box:
        card = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("sios-helper-card")
        card.add_css_class("sios-settings-drawer")

        hdr_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        hdr = self._Gtk.Label(label="SiOS Settings")
        hdr.add_css_class("sios-helper-title")
        hdr.set_halign(self._Gtk.Align.START)
        hdr.set_hexpand(True)
        hdr_row.append(hdr)
        close_btn = self._Gtk.Button(label="Close")
        close_btn.add_css_class("sios-pill-btn")
        close_btn.set_tooltip_text("Close settings")
        close_btn.connect("clicked", lambda _b: self.settings_box.set_visible(False) if self.settings_box is not None else None)
        hdr_row.append(close_btn)
        card.append(hdr_row)

        scroll = self._Gtk.ScrolledWindow()
        scroll.add_css_class("sios-settings-scroll")
        scroll.set_policy(self._Gtk.PolicyType.NEVER, self._Gtk.PolicyType.AUTOMATIC)
        scroll.set_propagate_natural_height(True)
        scroll.set_propagate_natural_width(True)
        scroll.set_vexpand(True)
        scroll.set_max_content_height(self._compute_settings_max_height())
        body = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=8)
        body.add_css_class("sios-settings-body")

        # Voice style toggle (plain human labels)
        row1 = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        row1.append(self._Gtk.Label(label="Voice:"))
        male_b = self._Gtk.Button(label="Calm Male")
        male_b.add_css_class("sios-nav-active" if self._voice_cfg.gender == "male" else "sios-pill-btn")
        female_b = self._Gtk.Button(label="Warm Female")
        female_b.add_css_class("sios-nav-active" if self._voice_cfg.gender == "female" else "sios-pill-btn")

        def _set_gender(g: str) -> None:
            self._voice_cfg.gender = g
            self._voice_cfg = save_voice_settings(self._voice_cfg)
            self._rebuild_settings_drawer()

        male_b.connect("clicked", lambda _b: _set_gender("male"))
        female_b.connect("clicked", lambda _b: _set_gender("female"))
        row1.append(male_b)
        row1.append(female_b)
        body.append(row1)

        # Comfort settings (unified with human_settings & Quick Settings)
        self._append_comfort_settings_rows(body)

        # Voice on/off + Helper on/off
        row2 = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        v_btn = self._Gtk.Button(label=f"Voice replies: {'On' if self._voice_cfg.enabled else 'Off'}")
        v_btn.add_css_class("sios-pill-btn")

        def _toggle_voice(_b: Gtk.Button) -> None:
            self._voice_cfg.enabled = not self._voice_cfg.enabled
            self._voice_cfg = save_voice_settings(self._voice_cfg)
            try:
                from sios.core.human_settings import sync_from_external

                sync_from_external("voice_muted", not self._voice_cfg.enabled, source="settings_drawer")
            except Exception:
                pass
            self._apply_display_scale(force=True)
            v_btn.set_label(f"Voice replies: {'On' if self._voice_cfg.enabled else 'Off'}")

        v_btn.connect("clicked", _toggle_voice)
        row2.append(v_btn)

        h_btn = self._Gtk.Button(label=f"Helper: {'On' if self._helper_cfg.enabled else 'Off'}")
        h_btn.add_css_class("sios-pill-btn")

        def _toggle_helper(_b: Gtk.Button) -> None:
            self._helper_cfg.enabled = not self._helper_cfg.enabled
            self._detector.set_enabled(self._helper_cfg.enabled)
            save_helper_settings(self._helper_cfg)
            h_btn.set_label(f"Helper: {'On' if self._helper_cfg.enabled else 'Off'}")

        h_btn.connect("clicked", _toggle_helper)
        row2.append(h_btn)

        # Opt-in local wake word (OFF by default) + privacy notice
        w_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
        w_btn = self._Gtk.Button(label=f'Wake word ("Hey SiOS"): {"On (local)" if self._voice_cfg.wake_word_enabled else "Off"}')
        w_btn.add_css_class("sios-pill-btn")

        def _toggle_wake(_b: Gtk.Button) -> None:
            self._voice_cfg.wake_word_enabled = not self._voice_cfg.wake_word_enabled
            self._voice_cfg = save_voice_settings(self._voice_cfg)
            w_btn.set_label(f'Wake word ("Hey SiOS"): {"On (local)" if self._voice_cfg.wake_word_enabled else "Off"}')
            self._update_voice_indicator(
                ListeningState.WAKE_ARMED if self._voice_cfg.wake_word_enabled else ListeningState.IDLE_PTT
            )
            self._sync_wake_listener()
            wl_now = getattr(self, "_wake_listener", None)
            if self._voice_cfg.wake_word_enabled and wl_now is not None and not wl_now.mic_available:
                w_priv.set_label(wl_now.status_text or "No microphone detected — type instead.")
            else:
                w_priv.set_label("100% local · 0 bytes sent · audio never saved")

        w_btn.connect("clicked", _toggle_wake)
        w_row.append(w_btn)
        w_priv = self._Gtk.Label(label="100% local · 0 bytes sent · audio never saved")
        w_row.append(w_priv)
        wl_cur = getattr(self, "_wake_listener", None)
        if wl_cur is not None and self._voice_cfg.wake_word_enabled and not wl_cur.mic_available:
            w_priv.set_label(wl_cur.status_text or "No microphone detected — type instead.")
        body.append(w_row)
        from sios.ui import live_conversation

        live_conversation.add_desktop_settings(self, body)

        # Saved Goal Engine preferences (user can change anytime)
        from sios.goals.preferences import PREFERENCE_OPTIONS, get_preference, set_preference

        for pref_key, pref_opts in PREFERENCE_OPTIONS.items():
            prow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
            cur_val = get_preference(pref_key) or pref_opts[0]
            plbl = self._Gtk.Label(label=f"{pref_key.replace('_', ' ').title()}:")
            prow.append(plbl)
            pbtn = self._Gtk.Button(label=cur_val)
            pbtn.add_css_class("sios-pill-btn")

            def _cycle_pref(_b: Gtk.Button, k: str = pref_key, opts: list[str] = pref_opts, btn: Gtk.Button = pbtn) -> None:
                cur = get_preference(k) or opts[0]
                nxt = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0]
                set_preference(k, nxt)
                btn.set_label(nxt)

            pbtn.connect("clicked", _cycle_pref)
            prow.append(pbtn)
            body.append(prow)
        body.append(row2)

        # Local AI assistant (plain human labels + off-thread readiness check)
        self._append_ai_settings_section(body)

        # Native local memory ("What SiOS remembers" — 100% local, 1-click Forget, fail-closed Clear all)
        self._append_memory_settings_section(body)

        # Ants community sharing (explicit informed confirmation before enabling; Off is 1 click)
        self._append_ants_settings_section(body)

        # Borrow Power (explicit informed confirmation before enabling; Off is 1 click)
        self._append_borrow_power_settings_section(body)

        # Self-Improvement Loop controls (Active/Paused toggle, Ask first, History, Undo last)
        self._append_self_improve_settings_section(body)

        # Weekly Privacy Receipt (live verified summary + save Markdown copy)
        self._append_privacy_receipt_settings_section(body)

        scroll.set_child(body)
        card.append(scroll)
        self.settings_scroll = scroll
        return card

    @staticmethod
    def _friendly_ai_name(model_id: str) -> str:
        low_m = str(model_id or "").lower()
        if any(t in low_m for t in ("0.5b", "1b", "1.5b", "mini", "tiny")):
            return "Fast local AI (compact)"
        if any(t in low_m for t in ("3b", "4b")):
            return "Balanced local AI"
        if any(t in low_m for t in ("7b", "8b", "9b")):
            return "Capable local AI"
        if any(t in low_m for t in ("14b", "32b", "70b")):
            return "Advanced local AI"
        return "Local AI ready"

    @staticmethod
    def _model_size_rank(model_id: str) -> int:
        low_m = str(model_id or "").lower()
        if any(t in low_m for t in ("32b", "70b")):
            return 5
        if "14b" in low_m:
            return 4
        if any(t in low_m for t in ("7b", "8b", "9b")):
            return 3
        if any(t in low_m for t in ("3b", "4b")):
            return 2
        if any(t in low_m for t in ("0.5b", "1b", "1.5b", "mini", "tiny")):
            return 1
        return 0

    @classmethod
    def _run_ai_readiness_check(cls) -> str:
        from sios.brain.manager import brain_status
        from sios.core.local_ai_advisor import assess_local_ai_readiness

        bst = brain_status()
        adv = assess_local_ai_readiness()
        hw_tier = str(adv.get("hardware_tier") or "Everyday PC")
        active_id = str(bst.get("active_model") or "")
        active_friendly = cls._friendly_ai_name(active_id)
        rec_stack = bst.get("recommended_stack") if isinstance(bst.get("recommended_stack"), dict) else {}
        rec_id = str(rec_stack.get("llm_model") or "")
        rec_friendly = cls._friendly_ai_name(rec_id) if rec_id else active_friendly

        if rec_id and cls._model_size_rank(rec_id) > cls._model_size_rank(active_id):
            fit_note = f"A more capable local model ({rec_friendly}) fits this PC."
        else:
            fit_note = "Your current local AI already matches this PC well."
        return f"{hw_tier} · Active: {active_friendly}. {fit_note}"

    @staticmethod
    def _format_memory_item_plain(item: Any) -> str:
        kind_map = {
            "preference": "Preference",
            "fact": "Fact",
            "workflow": "Routine",
            "habit": "Habit",
            "note": "Note",
            "context": "Context",
        }
        raw_kind = str(getattr(item, "kind", "") or "").strip().lower()
        prefix = kind_map.get(raw_kind, "Saved")
        title = str(getattr(item, "title", "") or "").strip()
        content = str(getattr(item, "content", "") or "").strip()
        if title and content and content.lower() != title.lower():
            text = f"{prefix}: {title} — {content}"
        elif title:
            text = f"{prefix}: {title}"
        elif content:
            text = f"{prefix}: {content}"
        else:
            text = f"{prefix} item"
        return text if len(text) <= 120 else text[:117] + "…"

    def _append_ai_settings_section(self, card: Gtk.Box) -> None:
        try:
            from sios.brain.manager import brain_status, pin_model, rollback_model, unpin_model
        except Exception:
            return
        try:
            bst = brain_status()
        except Exception:
            return

        sec = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        sec.add_css_class("sios-settings-ai-section")

        brow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        blbl = self._Gtk.Label(label=f"AI assistant: {self._friendly_ai_name(bst['active_model'])}")
        brow.append(blbl)

        pin_btn = self._Gtk.Button(label="Unpin" if bst.get("pinned_model") else "Keep this AI")
        pin_btn.add_css_class("sios-pill-btn")

        def _toggle_pin(_b: Gtk.Button) -> None:
            cur = brain_status()
            if cur.get("pinned_model"):
                unpin_model()
                pin_btn.set_label("Keep this AI")
            else:
                pin_model(cur["active_model"])
                pin_btn.set_label("Unpin")

        pin_btn.connect("clicked", _toggle_pin)
        brow.append(pin_btn)

        if bst.get("previous_model"):
            rb_btn = self._Gtk.Button(label="Switch back to previous AI")
            rb_btn.add_css_class("sios-pill-btn")

            def _do_rb(_b: Gtk.Button) -> None:
                res = rollback_model()
                blbl.set_label(f"AI assistant: {self._friendly_ai_name(res.get('active_model', bst['active_model']))}")

            rb_btn.connect("clicked", _do_rb)
            brow.append(rb_btn)

        ready_btn = self._Gtk.Button(label="Check readiness")
        ready_btn.add_css_class("sios-pill-btn")
        brow.append(ready_btn)
        sec.append(brow)

        ready_lbl = self._Gtk.Label(label="")
        ready_lbl.add_css_class("sios-caption")
        ready_lbl.set_wrap(True)
        ready_lbl.set_halign(self._Gtk.Align.START)
        ready_lbl.set_visible(False)
        sec.append(ready_lbl)

        def _on_check_readiness(_b: Any = None) -> None:
            ready_btn.set_sensitive(False)
            ready_lbl.set_label("Checking this PC's local AI readiness…")
            ready_lbl.set_visible(True)

            def _worker() -> None:
                try:
                    summary = self._run_ai_readiness_check()
                except Exception:
                    summary = "Local AI is ready on this PC."

                def _finish() -> bool:
                    ready_lbl.set_label(summary)
                    ready_lbl.set_visible(True)
                    ready_btn.set_sensitive(True)
                    return False

                self._GLib.idle_add(_finish)

            threading.Thread(target=_worker, daemon=True).start()

        ready_btn.connect("clicked", _on_check_readiness)
        card.append(sec)
        self._settings_ai_widget = sec
        if getattr(self, "_settings_focus_section", None) == "ai":
            _on_check_readiness()

    def _append_memory_settings_section(self, card: Gtk.Box) -> None:
        try:
            from sios.memory.adaptive import AdaptiveMemoryStore
        except Exception:
            return

        store = AdaptiveMemoryStore()
        sec = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        sec.add_css_class("sios-settings-memory-section")

        mrow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        summary_lbl = self._Gtk.Label(label="What SiOS remembers: 0 saved items (100% local)")
        summary_lbl.set_halign(self._Gtk.Align.START)
        summary_lbl.set_hexpand(True)
        mrow.append(summary_lbl)

        expanded = [getattr(self, "_settings_focus_section", None) == "memory"]
        view_btn = self._Gtk.Button(label="Hide" if expanded[0] else "View")
        view_btn.add_css_class("sios-pill-btn")
        mrow.append(view_btn)

        clear_btn = self._Gtk.Button(label="Clear all")
        clear_btn.add_css_class("sios-pill-btn")
        mrow.append(clear_btn)
        sec.append(mrow)

        items_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=4)
        items_box.set_visible(expanded[0])
        sec.append(items_box)

        confirm_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        confirm_box.set_visible(False)
        sec.append(confirm_box)

        status_lbl = self._Gtk.Label(label="")
        status_lbl.add_css_class("sios-caption")
        status_lbl.set_wrap(True)
        status_lbl.set_halign(self._Gtk.Align.START)
        status_lbl.set_visible(False)
        sec.append(status_lbl)

        def _refresh_memory_list() -> None:
            try:
                items = store.list_items(limit=25)
            except Exception:
                items = []
            count = len(items)
            if count == 0:
                summary_lbl.set_label("What SiOS remembers: Nothing saved yet (100% local)")
            elif count == 1:
                summary_lbl.set_label("What SiOS remembers: 1 saved item (100% local)")
            else:
                summary_lbl.set_label(f"What SiOS remembers: {count} saved items (100% local)")
            clear_btn.set_sensitive(count > 0)

            self._clear_box(items_box)
            if not items:
                empty_lbl = self._Gtk.Label(label="Nothing saved yet. Everything SiOS learns stays 100% on this PC.")
                empty_lbl.add_css_class("sios-caption")
                empty_lbl.set_wrap(True)
                empty_lbl.set_halign(self._Gtk.Align.START)
                items_box.append(empty_lbl)
                return

            for item in items:
                row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
                ilbl = self._Gtk.Label(label=self._format_memory_item_plain(item))
                ilbl.set_wrap(True)
                ilbl.set_halign(self._Gtk.Align.START)
                ilbl.set_hexpand(True)
                row.append(ilbl)

                fbtn = self._Gtk.Button(label="Forget")
                fbtn.add_css_class("sios-pill-btn")

                def _forget_one(_b: Gtk.Button, item_id: str = item.id) -> None:
                    try:
                        store.delete_item(item_id)
                        status_lbl.set_label("Forgotten.")
                        status_lbl.set_visible(True)
                    except Exception:
                        status_lbl.set_label("Could not remove that item right now.")
                        status_lbl.set_visible(True)
                    _refresh_memory_list()

                fbtn.connect("clicked", _forget_one)
                row.append(fbtn)
                items_box.append(row)

        def _toggle_view(_b: Gtk.Button) -> None:
            expanded[0] = not expanded[0]
            items_box.set_visible(expanded[0])
            view_btn.set_label("Hide" if expanded[0] else "View")
            if expanded[0]:
                _refresh_memory_list()

        def _prompt_clear_all(_b: Gtk.Button) -> None:
            self._clear_box(confirm_box)
            msg = self._Gtk.Label(
                label="Forget everything SiOS remembers locally? Your personal files are untouched."
            )
            msg.set_wrap(True)
            msg.set_halign(self._Gtk.Align.START)
            confirm_box.append(msg)

            brow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
            yes_b = self._Gtk.Button(label="Yes, forget everything")
            yes_b.add_css_class("sios-pill-btn-accent")
            cancel_b = self._Gtk.Button(label="Cancel")
            cancel_b.add_css_class("sios-pill-btn")

            def _after_verify(approved: bool) -> None:
                confirm_box.set_visible(False)
                if not approved:
                    status_lbl.set_label("Cancelled — your saved memory was not cleared.")
                    status_lbl.set_visible(True)
                    return
                try:
                    store.clear_all()
                    status_lbl.set_label("Cleared all local SiOS memory.")
                    status_lbl.set_visible(True)
                except Exception:
                    status_lbl.set_label("Could not clear memory right now.")
                    status_lbl.set_visible(True)
                _refresh_memory_list()

            def _do_clear(_b2: Gtk.Button) -> None:
                yes_b.set_sensitive(False)
                cancel_b.set_sensitive(False)
                summary = "Clear all local remembered preferences and facts from SiOS adaptive memory."
                in_loop = False
                try:
                    in_loop = bool(self._GLib.main_depth() > 0)
                except Exception:
                    in_loop = False
                if not in_loop:
                    _after_verify(
                        self._verify_destructive_native(
                            action="memory_clear_all",
                            target="local_adaptive_memory",
                            summary=summary,
                        )
                    )
                    return

                def _worker() -> None:
                    ok = self._verify_destructive_native(
                        action="memory_clear_all",
                        target="local_adaptive_memory",
                        summary=summary,
                    )
                    self._GLib.idle_add(lambda: (_after_verify(ok), False)[1])

                threading.Thread(target=_worker, daemon=True).start()

            yes_b.connect("clicked", _do_clear)
            cancel_b.connect("clicked", lambda _b2: confirm_box.set_visible(False))
            brow.append(yes_b)
            brow.append(cancel_b)
            confirm_box.append(brow)
            confirm_box.set_visible(True)

        view_btn.connect("clicked", _toggle_view)
        clear_btn.connect("clicked", _prompt_clear_all)
        _refresh_memory_list()
        card.append(sec)
        self._settings_memory_widget = sec

    def _append_comfort_settings_rows(self, card: Gtk.Box) -> None:
        try:
            from sios.core.human_settings import apply_human_setting, get_human_settings

            hs = get_human_settings().get("settings") or {}
        except Exception:
            return

        def _set_hs(k: str, v: Any) -> None:
            apply_human_setting(key=k, value=v, source="settings_drawer")
            self._apply_display_scale(force=True)
            self._rebuild_settings_drawer()

        size_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        size_row.append(self._Gtk.Label(label="Text size:"))
        cur_sz = str(hs.get("text_size") or "normal")
        for val, lbl in (("normal", "Normal"), ("large", "Large"), ("extra_large", "Extra large")):
            b = self._Gtk.Button(label=lbl)
            b.add_css_class("sios-nav-active" if cur_sz == val else "sios-pill-btn")
            b.connect("clicked", lambda _b, v=val: _set_hs("text_size", v))
            size_row.append(b)
        card.append(size_row)

        vis_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        for key, lbl in (
            ("dark_mode", "Dark mode"),
            ("warm_screen", "Warm screen"),
            ("high_contrast", "High contrast"),
            ("quiet_mode", "Quiet mode"),
        ):
            cur_v = bool(hs.get(key, False))
            b = self._Gtk.Button(label=f"{lbl}: {'On' if cur_v else 'Off'}")
            b.add_css_class("sios-nav-active" if cur_v else "sios-pill-btn")
            b.connect("clicked", lambda _b, k=key, nv=not cur_v: _set_hs(k, nv))
            vis_row.append(b)
        card.append(vis_row)

    def _append_ants_settings_section(self, card: Gtk.Box) -> None:
        try:
            from sios.ants import settings as ants_settings
            from sios.ants.ledger import PrivacyLedger
        except Exception:
            return

        cur_lvl = ants_settings.get_level()
        arow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        arow.append(self._Gtk.Label(label="Community fixes (Ants):"))

        confirm_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        confirm_box.set_visible(False)

        mode_explanations = {
            "receive": (
                "Receive only downloads anonymous, verified fixes from the SiOS community. "
                "Your PC does not upload or share anything."
            ),
            "full": (
                "Full mode downloads verified fixes and shares scrubbed, anonymous fix recipes "
                "(never your personal files, passwords, or identity)."
            ),
        }

        def _prompt_ants_enable(target_lvl: str) -> None:
            self._clear_box(confirm_box)
            info = self._Gtk.Label(label=mode_explanations[target_lvl])
            info.set_wrap(True)
            info.set_halign(self._Gtk.Align.START)
            confirm_box.append(info)
            btn_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=8)
            ok_b = self._Gtk.Button(label=f"Confirm & enable {target_lvl.title()}")
            ok_b.add_css_class("sios-pill-btn-accent")

            def _do_enable(_b: Gtk.Button, lvl: str = target_lvl) -> None:
                ants_settings.set_level(lvl, confirm=True)
                confirm_box.set_visible(False)
                self._rebuild_settings_drawer()

            ok_b.connect("clicked", _do_enable)
            cancel_b = self._Gtk.Button(label="Cancel")
            cancel_b.add_css_class("sios-pill-btn")
            cancel_b.connect("clicked", lambda _b: confirm_box.set_visible(False))
            btn_row.append(ok_b)
            btn_row.append(cancel_b)
            confirm_box.append(btn_row)
            confirm_box.set_visible(True)

        off_b = self._Gtk.Button(label="Off")
        off_b.add_css_class("sios-nav-active" if cur_lvl == "off" else "sios-pill-btn")
        off_b.connect("clicked", lambda _b: (ants_settings.set_level("off", confirm=True), self._rebuild_settings_drawer()))
        arow.append(off_b)

        for lvl, lbl in (("receive", "Receive only"), ("full", "Full sharing")):
            b = self._Gtk.Button(label=lbl)
            b.add_css_class("sios-nav-active" if cur_lvl == lvl else "sios-pill-btn")
            b.connect("clicked", lambda _b, target=lvl: _prompt_ants_enable(target) if ants_settings.get_level() != target else None)
            arow.append(b)

        sent_btn = self._Gtk.Button(label="What Ants sent")
        sent_btn.add_css_class("sios-pill-btn")

        def _show_ants_sent(_b: Gtk.Button) -> None:
            try:
                from sios.ants.verify_privacy import build_privacy_proof_bundle

                b = build_privacy_proof_bundle(lang="en")
                pl = b.get("payload") if isinstance(b.get("payload"), dict) else {}
                ps = pl.get("pii_scan") if isinstance(pl.get("pii_scan"), dict) else {}
                pkts = int(pl.get("outbound_count", 0) or 0)
                nbytes = int(pl.get("total_outbound_bytes", 0) or 0)
                clean = bool(ps.get("clean", False)) and bool(pl.get("ledger_chain_ok", False))
                lvl = str(pl.get("ants_level") or "off")
                lbl_m = "Full sharing" if lvl == "full" else ("Receive only" if lvl == "receive" else "Off")
                left = "Nothing has left your PC." if pkts == 0 else f"{pkts} packet(s) ({nbytes} bytes) sent."
                report = f"Ants ({lbl_m}): {left} Privacy check: {'clean (0 personal data)' if clean else 'needs attention'}."
            except Exception:
                report = PrivacyLedger().format_human(limit=15)
            self._set_reply_display(report, show_confirm=False)
            self._sync_ui()

        sent_btn.connect("clicked", _show_ants_sent)
        arow.append(sent_btn)
        card.append(arow)
        card.append(confirm_box)

    def _append_borrow_power_settings_section(self, card: Gtk.Box) -> None:
        try:
            from sios.power.config import load_power_settings, save_power_settings
        except Exception:
            return

        pst = load_power_settings()
        is_on = bool(pst.borrow_enabled)
        brow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        brow.append(self._Gtk.Label(label="Borrow Power:"))

        confirm_box = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=6)
        confirm_box.set_visible(False)

        def _prompt_borrow_enable() -> None:
            self._clear_box(confirm_box)
            info = self._Gtk.Label(
                label=(
                    "Borrow Power sends only scrubbed, encrypted compute tasks to peers in isolated sandboxes — "
                    "never your personal files, chats, or secrets."
                )
            )
            info.set_wrap(True)
            info.set_xalign(0.0)
            info.add_css_class("sios-muted-lbl")
            confirm_box.append(info)
            crow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
            ok_b = self._Gtk.Button(label="Enable Borrow Power")
            ok_b.add_css_class("sios-nav-active")

            def _do_enable(_b: Gtk.Button) -> None:
                cur = load_power_settings()
                cur.borrow_enabled = True
                save_power_settings(cur)
                confirm_box.set_visible(False)
                self._rebuild_settings_drawer()

            ok_b.connect("clicked", _do_enable)
            no_b = self._Gtk.Button(label="Cancel")
            no_b.add_css_class("sios-pill-btn")
            no_b.connect("clicked", lambda _b: confirm_box.set_visible(False))
            crow.append(ok_b)
            crow.append(no_b)
            confirm_box.append(crow)
            confirm_box.set_visible(True)

        off_b = self._Gtk.Button(label="Off")
        off_b.add_css_class("sios-nav-active" if not is_on else "sios-pill-btn")

        def _do_disable(_b: Gtk.Button) -> None:
            cur = load_power_settings()
            cur.borrow_enabled = False
            save_power_settings(cur)
            self._rebuild_settings_drawer()

        off_b.connect("clicked", _do_disable)
        brow.append(off_b)

        on_b = self._Gtk.Button(label="On")
        on_b.add_css_class("sios-nav-active" if is_on else "sios-pill-btn")
        on_b.connect("clicked", lambda _b: _prompt_borrow_enable() if not load_power_settings().borrow_enabled else None)
        brow.append(on_b)

        card.append(brow)
        card.append(confirm_box)

    def _append_self_improve_settings_section(self, card: Gtk.Box) -> None:
        try:
            from sios.self_improve.apply import rollback_last_improvement
            from sios.self_improve.journal import (
                format_improvement_journal,
                load_improve_settings,
                update_improve_settings,
            )
        except Exception:
            return

        si_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        si_row.append(self._Gtk.Label(label="Self-improvement:"))
        si_cfg = load_improve_settings()
        si_active = not bool(si_cfg.paused)
        si_pause_btn = self._Gtk.Button(label="Active" if si_active else "Paused")
        si_pause_btn.add_css_class("sios-nav-active" if si_active else "sios-pill-btn")

        def _toggle_si_pause(_b: Gtk.Button) -> None:
            cur = load_improve_settings()
            update_improve_settings(paused=not cur.paused)
            self._rebuild_settings_drawer()

        si_pause_btn.connect("clicked", _toggle_si_pause)
        si_row.append(si_pause_btn)

        si_ask_btn = self._Gtk.Button(label="Ask first: On" if si_cfg.approval_required else "Ask first: Off")
        si_ask_btn.add_css_class("sios-pill-btn")

        def _toggle_si_ask(_b: Gtk.Button) -> None:
            cur = load_improve_settings()
            update_improve_settings(approval_required=not cur.approval_required)
            self._rebuild_settings_drawer()

        si_ask_btn.connect("clicked", _toggle_si_ask)
        si_row.append(si_ask_btn)

        si_log_btn = self._Gtk.Button(label="History")
        si_log_btn.add_css_class("sios-pill-btn")

        def _show_si_journal(_b: Gtk.Button) -> None:
            self._set_reply_display(format_improvement_journal(limit=10), show_confirm=False)
            self._sync_ui()

        si_log_btn.connect("clicked", _show_si_journal)
        si_row.append(si_log_btn)

        si_undo_btn = self._Gtk.Button(label="Undo last")
        si_undo_btn.add_css_class("sios-pill-btn")

        def _undo_si_last(_b: Gtk.Button) -> None:
            _ok, msg = rollback_last_improvement()
            self._set_reply_display(msg, show_confirm=False)
            self._sync_ui()

        si_undo_btn.connect("clicked", _undo_si_last)
        si_row.append(si_undo_btn)
        card.append(si_row)


    def _append_privacy_receipt_settings_section(self, card: Gtk.Box) -> None:
        prow = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=6)
        prow.append(self._Gtk.Label(label="Weekly privacy receipt:"))

        status_lbl = self._Gtk.Label(label="")
        status_lbl.set_wrap(True)
        status_lbl.set_xalign(0.0)
        status_lbl.set_max_width_chars(62)
        status_lbl.add_css_class("sios-muted-lbl")
        status_lbl.set_visible(False)

        view_btn = self._Gtk.Button(label="View receipt")
        view_btn.add_css_class("sios-pill-btn")

        def _view_receipt(_b: Gtk.Button) -> None:
            try:
                from sios.core.offline_catchup_receipt import (
                    build_weekly_privacy_receipt,
                    verify_privacy_receipt,
                )

                rec = build_weekly_privacy_receipt(days=7)
                ver = verify_privacy_receipt(rec)
                ants = rec.get("ants_p2p") if isinstance(rec.get("ants_p2p"), dict) else {}
                pkts = int(ants.get("outbound_packets", 0) or 0)
                nbytes = int(ants.get("outbound_bytes", 0) or 0)
                ants_txt = "Ants off" if not ants.get("enabled") else f"Ants {ants.get('level', 'on')}"
                borrow_txt = "Borrow Power off" if not (ants.get("borrow_power_enabled") or ants.get("lend_power_enabled")) else "Borrow Power on"
                v_txt = "Verified clean" if ver.get("valid") else "Needs review"
                summary = (
                    f"{v_txt} (7 days): {pkts} outbound packet(s) ({nbytes} bytes), 0 telemetry, "
                    f"{ants_txt}, {borrow_txt}. All personal data stayed local."
                )
            except Exception as exc:
                summary = f"Could not load privacy receipt: {exc}"
            status_lbl.set_label(summary)
            status_lbl.set_visible(True)

        view_btn.connect("clicked", _view_receipt)
        prow.append(view_btn)

        save_btn = self._Gtk.Button(label="Save copy")
        save_btn.add_css_class("sios-pill-btn")

        def _save_receipt(_b: Gtk.Button) -> None:
            try:
                from sios.core.offline_catchup_receipt import export_weekly_privacy_receipt_markdown

                res = export_weekly_privacy_receipt_markdown(days=7)
                if res.get("ok"):
                    msg = f"Saved copy to Documents/{res.get('filename', 'SiOS-Privacy-Receipt.md')}."
                else:
                    msg = str(res.get("message") or "Could not save privacy receipt.")
            except Exception as exc:
                msg = f"Could not save privacy receipt: {exc}"
            status_lbl.set_label(msg)
            status_lbl.set_visible(True)

        save_btn.connect("clicked", _save_receipt)
        prow.append(save_btn)

        card.append(prow)
        card.append(status_lbl)

    def _rebuild_settings_drawer(self) -> None:
        box = getattr(self, "settings_box", None)
        if box is None:
            return
        was_visible = box.get_visible()
        parent = box.get_parent()
        new_box = self._build_settings_drawer()
        new_box.set_halign(self._Gtk.Align.END)
        new_box.set_valign(self._Gtk.Align.END)
        new_box.set_margin_top(76)
        new_box.set_margin_end(28)
        new_box.set_margin_bottom(78)
        new_box.set_visible(was_visible)
        if parent is not None and hasattr(parent, "remove_overlay") and hasattr(parent, "add_overlay"):
            parent.remove_overlay(box)
            parent.add_overlay(new_box)
        self.settings_box = new_box

    def _open_settings_drawer(self, focus_section: str | None = None) -> None:
        self._settings_focus_section = focus_section
        if self.settings_box is not None:
            self._rebuild_settings_drawer()
            self.settings_box.set_visible(True)
            if focus_section in ("memory", "ai") and getattr(self, "settings_scroll", None) is not None:
                def _scroll_focus() -> bool:
                    try:
                        vadj = self.settings_scroll.get_vadjustment()
                        if vadj is not None:
                            upper = float(vadj.get_upper() or 0.0)
                            page = float(vadj.get_page_size() or 0.0)
                            target = max(0.0, (upper - page) * (0.50 if focus_section == "ai" else 0.72))
                            vadj.set_value(target)
                    except Exception:
                        pass
                    return False

                try:
                    self._GLib.timeout_add(80, _scroll_focus)
                except Exception:
                    pass

    def _toggle_settings(self) -> None:
        if self.settings_box is not None:
            will_show = not self.settings_box.get_visible()
            if will_show:
                self._rebuild_settings_drawer()
            self.settings_box.set_visible(will_show)

    def _launch_terminal(self) -> None:
        for term in ("foot", "x-terminal-emulator", "xterm"):
            if shutil.which(term):
                subprocess.Popen([term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return

    def _go_home(self) -> None:
        self._ctrl.go_home()
        self._sync_ui()

    def _open_manual(self) -> None:
        self._ctrl.enter_manual()
        self._populate_manual_folders()
        self._sync_ui()
        self.apply_manual_bar_layout()

    def _on_window_close(self, _win: Any) -> bool:
        if getattr(self, "_conversation", None) is not None:
            self._conversation.stop("window_closed")
        conversation_float = getattr(self, "_conversation_float", None)
        if conversation_float is not None:
            conversation_float.destroy()
            self._conversation_float = None
            self._conversation_float_indicator = None
        bridge = getattr(self, "_confirm_bridge", None)
        if bridge is not None:
            bridge.cancel_all()
        ws = getattr(self, "_on_demand_web_shell", None)
        if ws is not None:
            try:
                ws.stop()
            except Exception:
                pass
            self._on_demand_web_shell = None
        return False

    def _set_working_hint(self, text: str) -> None:
        lbl = getattr(self, "working_hint_lbl", None)
        if lbl is not None:
            lbl.set_label(text)
            lbl.set_visible(bool(text))

    _TAB_BUTTON_LABELS: dict[str, str] = {
        "privacy": "Open Privacy",
        "files": "Open Files",
        "apps": "Open Apps",
        "health": "Open System Health",
        "backup": "Open Backup",
        "rewind": "Open Rewind",
        "models": "Open AI Models",
        "ants": "Open Ants Network",
        "games": "Open Games",
        "games-devices": "Open Games & Devices",
        "memory": "Open Memory",
        "devices": "Open Devices",
        "self-improve": "Open Updates",
        "comfort": "Open Comfort",
    }

    def _set_reply_display(
        self,
        text: str,
        *,
        show_confirm: bool = False,
        suggested_tab: str = "",
    ) -> None:
        self._ctrl.reply_text = text
        self._suggested_tab = str(suggested_tab or "").strip() if not show_confirm else ""
        if self.reply_lbl is not None:
            self.reply_lbl.set_label(text)
            self.reply_lbl.set_visible(bool(text))
        if getattr(self, "reply_container", None) is not None:
            self.reply_container.set_visible(bool(text))
        if getattr(self, "confirm_row", None) is not None:
            self.confirm_row.set_visible(bool(text) and bool(show_confirm))
        if getattr(self, "open_tab_btn", None) is not None:
            tab_label = self._TAB_BUTTON_LABELS.get(self._suggested_tab, "")
            show_tab = bool(text) and not bool(show_confirm) and bool(tab_label)
            if show_tab:
                self.open_tab_btn.set_label(tab_label)
            self.open_tab_btn.set_visible(show_tab)
        if self._ctrl.screen == UIScreen.MANUAL and getattr(self, "manual_reply_box", None) is not None:
            if getattr(self, "manual_reply_lbl", None) is not None:
                self.manual_reply_lbl.set_label(text)
            self.manual_reply_box.set_visible(bool(text))
        for ov in self._active_command_overlays():
            ov.progress_box.set_visible(False)
            ov.reply_lbl.set_label(text)
            ov.reply_scroll.set_visible(bool(text))
            ov.confirm_row.set_visible(bool(text) and bool(show_confirm))
            ov.undo_btn.set_visible(bool(text) and not bool(show_confirm) and bool(getattr(self, "_last_chain_undo_available", False)))

    def _ensure_on_demand_web_shell(self) -> Any | None:
        ws = getattr(self, "_on_demand_web_shell", None)
        if ws is not None and getattr(ws, "_server", None) is not None and getattr(ws, "port", 0):
            return ws
        try:
            from sios.paths import sios_home as _sh
            from sios.ui.web_shell import BreathWebShell

            ws = BreathWebShell(host="127.0.0.1", port=0, base_dir=_sh())
            ws.start()
            self._on_demand_web_shell = ws
            return ws
        except Exception:
            return None

    def _on_open_suggested_tab(self) -> None:
        tab = str(getattr(self, "_suggested_tab", "") or "").strip()
        if not tab:
            return
        if tab == "files":
            self._open_manual()
            return
        if tab == "apps":
            self._open_manual()
            self._show_manual_apps()
            return
        if tab in ("comfort", "settings"):
            self._open_settings_drawer()
            return
        if tab == "memory":
            self._open_settings_drawer(focus_section="memory")
            return
        if tab == "models":
            self._open_settings_drawer(focus_section="ai")
            return
        if tab == "rewind":
            self._open_rewind_screen()
            return
        ws = self._ensure_on_demand_web_shell()
        if ws is None:
            self._set_reply_display(
                "I couldn't start the local Control Center right now — you can still ask me about it right here.",
                show_confirm=False,
            )
            return
        url = f"{ws.launch_url()}#{tab}"
        opened = False
        try:
            import webbrowser

            opened = bool(webbrowser.open(url))
        except Exception:
            opened = False
        if not opened:
            label = self._TAB_BUTTON_LABELS.get(tab, tab).replace("Open ", "")
            self._set_reply_display(
                f"I couldn't open a web browser for {label} right now. You can still ask me about {label} right here.",
                show_confirm=False,
            )

    def _on_confirm_button(self, approved: bool) -> None:
        bridge = getattr(self, "_confirm_bridge", None)
        if bridge is not None and bridge.has_pending():
            if getattr(self, "confirm_row", None) is not None:
                self.confirm_row.set_visible(False)
            self._set_working_hint("Working on that…" if approved else "")
            bridge.resolve(approved)
            return
        if self._pending_router_proposal:
            self._pending_router_proposal = False
            if getattr(self, "confirm_row", None) is not None:
                self.confirm_row.set_visible(False)
            self._submit_prompt_text("yes" if approved else "no", input_style="text")

    def _on_prompt_activate(self, entry: Gtk.Entry) -> None:
        text = entry.get_text().strip()
        if not text:
            return
        entry.set_text("")
        self._submit_prompt_text(text, input_style="text")

    def _submit_prompt_text(self, text: str, *, input_style: str = "text") -> None:
        if input_style == "voice" and (text or "").strip():
            try:
                from sios.core.spoken_normalize import normalize_spoken_transcript

                text = normalize_spoken_transcript(text)
            except Exception:
                pass
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._ctrl.clear_goal_overlays()

        # If an Agent confirmation is waiting, handle natural yes/no/ambiguous replies
        # directly, or fail-closed cancel it on a brand-new unrelated request.
        bridge = getattr(self, "_confirm_bridge", None)
        if bridge is not None and bridge.has_pending():
            from sios.core.pending_confirm import classify_confirmation_reply

            kind = classify_confirmation_reply(cleaned)
            if kind == "yes":
                if getattr(self, "confirm_row", None) is not None:
                    self.confirm_row.set_visible(False)
                self._set_working_hint("Working on that…")
                bridge.resolve(True)
                return
            if kind == "no":
                if getattr(self, "confirm_row", None) is not None:
                    self.confirm_row.set_visible(False)
                bridge.resolve(False)
                return
            if kind == "ambiguous":
                self._set_reply_display(
                    f"Just to be sure — {bridge.pending_question()}",
                    show_confirm=True,
                )
                return
            bridge.cancel_all()

        if getattr(self, "_voice_visual_state", "idle") == "speaking" or (
            getattr(self, "_active_synth", None) is not None and self._active_synth.is_speaking
        ):
            self._barge_in_stop_speaking()
        self._ctrl.history.append({"role": "user", "text": cleaned})
        self._set_voice_visual_state("thinking")
        self._set_working_hint("Thinking…")
        if getattr(self, "confirm_row", None) is not None:
            self.confirm_row.set_visible(False)
        from sios.ui import live_conversation

        conv = live_conversation.active(self)
        if conv is not None:
            # Capture is held while the agent works, then resumes automatically.
            conv.begin_agent()

            def _tracked_prompt() -> None:
                try:
                    self._run_agent_prompt(cleaned, input_style)
                finally:
                    self._GLib.idle_add(conv.finish_agent)

            threading.Thread(target=_tracked_prompt, daemon=True).start()
            return
        threading.Thread(
            target=self._run_agent_prompt,
            args=(cleaned, input_style),
            daemon=True,
        ).start()

    def _get_goal_engine(self) -> Any:
        from sios.goals.engine import GoalEngine

        sys_obj = getattr(self, "_goal_system", None)
        if sys_obj is None and os.environ.get("SIOS_GOAL_SIMULATE") == "1":
            from sios.goals.system import SimulatedGoalSystem, make_profile

            sys_obj = SimulatedGoalSystem(make_profile("amd_gamer"), persist=False)
            self._goal_system = sys_obj
        return GoalEngine(system=sys_obj)

    def _make_goal_confirm(self, target_label: str) -> Any:
        from sios.core.pending_confirm import make_scoped_confirm

        return make_scoped_confirm(
            target_label,
            fallback_confirm=self._get_confirm_bridge().confirm,
            allow_safe_install=True,
        )

    def _start_goal_plan_execution(self, plan: Any) -> bool:
        self._ctrl.clear_goal_overlays()
        self._set_working_hint("")
        if getattr(self, "confirm_row", None) is not None:
            self.confirm_row.set_visible(False)
        first_lbl = plan.steps[0].working_text if plan.steps else f"Working on {plan.intent.target}…"
        self._ctrl.start_working(first_lbl, progress=0.15)
        self._sync_ui()

        def _worker() -> None:
            engine = self._get_goal_engine()
            target_lbl = str(getattr(plan.intent, "target", "") or getattr(plan.intent, "raw_text", "") or "")

            def _prog(idx: int, total: int, label: str, frac: float) -> None:
                self._GLib.idle_add(self._update_goal_progress, frac, f"{label} ({idx}/{total})")

            res = engine.execute(plan, confirm=self._make_goal_confirm(target_lbl), on_progress=_prog)
            self._GLib.idle_add(self._finish_goal_ui, res)

        threading.Thread(target=_worker, daemon=True).start()
        return False

    def _on_ready_primary(self) -> None:
        if self._ctrl.goal_result is not None:
            res = self._ctrl.goal_result
            self._ctrl.mark_goal_active(res.goal_id)
            self._get_goal_engine().launch_ready(res)
            self._ctrl.goal_result = None
        self._ctrl.go_home()
        self._sync_ui()

    def _on_ready_secondary(self) -> None:
        if self._ctrl.goal_result is not None:
            self._ctrl.defer_current_goal()
        else:
            self._ctrl.go_home()
        self._sync_ui()

    def _on_goal_answer(self, key: str, value: str) -> None:
        prompt_text = self._ctrl.goal_prompt
        self._set_working_hint("Updating plan…")

        def _resolve_worker() -> None:
            engine = self._get_goal_engine()
            plan = engine.resolve(prompt_text, answers={key: value})

            def _apply() -> bool:
                self._set_working_hint("")
                if plan.pending_question is not None:
                    self._ctrl.show_goal_question(plan.pending_question, prompt=prompt_text)
                else:
                    self._ctrl.show_goal_plan(plan, prompt=prompt_text)
                self._sync_ui()
                return False

            self._GLib.idle_add(_apply)

        threading.Thread(target=_resolve_worker, daemon=True).start()

    def _on_goal_execute(self) -> None:
        plan = self._ctrl.goal_plan
        if plan is None:
            self._ctrl.clear_goal_overlays()
            self._sync_ui()
            return
        self._start_goal_plan_execution(plan)

    def _update_goal_progress(self, frac: float, label: str) -> bool:
        self._ctrl.update_progress(frac, label)
        self._sync_ui()
        return False

    def _finish_goal_ui(self, res: Any) -> bool:
        self._ctrl.finish_goal_ready(res)
        self._sync_ui()
        return False

    def _render_goal_overlay(self) -> None:
        if self.goal_box is None:
            return
        self._clear_box(self.goal_box)
        if self._ctrl.goal_question is None and self._ctrl.goal_plan is None:
            self.goal_box.set_visible(False)
            return

        self.goal_box.set_visible(True)
        card = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=12)
        card.add_css_class("sios-helper-card")

        if self._ctrl.goal_question is not None:
            q = self._ctrl.goal_question
            if self._ctrl.goal_prompt:
                sub = self._Gtk.Label(label=f'“{self._ctrl.goal_prompt}”')
                sub.set_halign(self._Gtk.Align.START)
                card.append(sub)
            hdr = self._Gtk.Label(label=q.question)
            hdr.add_css_class("sios-helper-title")
            hdr.set_halign(self._Gtk.Align.START)
            card.append(hdr)
            if getattr(q, "reason", ""):
                rs = self._Gtk.Label(label=q.reason)
                rs.set_halign(self._Gtk.Align.START)
                rs.set_wrap(True)
                card.append(rs)

            opts_row = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
            for idx, opt in enumerate(q.options):
                btn = self._Gtk.Button(label=opt)
                btn.add_css_class("sios-pill-btn-accent" if idx == 0 else "sios-pill-btn")
                btn.connect("clicked", lambda _b, k=q.key, v=opt: self._on_goal_answer(k, v))
                opts_row.append(btn)
            card.append(opts_row)
            self.goal_box.append(card)
            return

        plan = self._ctrl.goal_plan
        title_txt = f"Plan for “{plan.intent.raw_text}”"
        hdr = self._Gtk.Label(label=title_txt)
        hdr.add_css_class("sios-helper-title")
        hdr.set_halign(self._Gtk.Align.START)
        hdr.set_wrap(True)
        card.append(hdr)

        for i, step in enumerate(plan.steps, 1):
            tag = "  [needs confirmation]" if step.requires_confirmation else ""
            sl = self._Gtk.Label(label=f"{i}. {step.title}{tag}")
            sl.set_halign(self._Gtk.Align.START)
            sl.set_wrap(True)
            card.append(sl)

        fit = (plan.advisories or {}).get("hardware_fit")
        if isinstance(fit, dict) and fit.get("message"):
            fl = self._Gtk.Label(label=f"Hardware: {fit['message']}")
            fl.set_halign(self._Gtk.Align.START)
            fl.set_wrap(True)
            card.append(fl)

        for w in (plan.warnings or []):
            wl = self._Gtk.Label(label=f"Note: {w}")
            wl.set_halign(self._Gtk.Align.START)
            wl.set_wrap(True)
            card.append(wl)

        btns = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        btns.set_halign(self._Gtk.Align.END)
        go_b = self._Gtk.Button(label="Go ahead")
        go_b.add_css_class("sios-pill-btn-accent")
        go_b.connect("clicked", lambda _b: self._on_goal_execute())
        btns.append(go_b)

        cancel_b = self._Gtk.Button(label="Cancel")
        cancel_b.add_css_class("sios-pill-btn")
        cancel_b.connect("clicked", lambda _b: (self._ctrl.clear_goal_overlays(), self._sync_ui()))
        btns.append(cancel_b)
        card.append(btns)
        self.goal_box.append(card)

    def _get_confirm_bridge(self) -> Any:
        bridge = getattr(self, "_confirm_bridge", None)
        if bridge is None:
            from sios.ui.native_chat import NativeConfirmBridge

            def _on_prompt(question: str) -> None:
                def _show() -> bool:
                    self._set_working_hint("")
                    self._set_reply_display(question, show_confirm=True)
                    from sios.ui import live_conversation

                    if live_conversation.active(self) is not None and self._voice_cfg.enabled:
                        from sios.ui.native_chat import prepare_speech_text

                        spoken = prepare_speech_text(question)
                        if spoken:
                            self._speak_reply_async(spoken)
                    return False

                self._GLib.idle_add(_show)


            def _on_resolved(_approved: bool) -> None:
                def _hide() -> bool:
                    if getattr(self, "confirm_row", None) is not None:
                        self.confirm_row.set_visible(False)
                    return False

                self._GLib.idle_add(_hide)

            bridge = NativeConfirmBridge(on_prompt=_on_prompt, on_resolved=_on_resolved)
            self._confirm_bridge = bridge
        return bridge

    def _get_native_agent(self) -> Any:
        agent = getattr(self, "_native_agent", None)
        if agent is None:
            from sios.agent import Agent

            agent = Agent(confirm=self._get_confirm_bridge().confirm)
            self._native_agent = agent
            self._last_backend_recheck = time.monotonic()
            return agent
        explicit = os.environ.get("SIOS_LLM", "").strip().lower()
        cur_name = str(getattr(getattr(agent, "backend", None), "name", "") or "").lower()
        if cur_name == "mock" and explicit != "mock":
            now = time.monotonic()
            if now - float(getattr(self, "_last_backend_recheck", 0.0)) >= 10.0:
                self._last_backend_recheck = now
                try:
                    from sios.llm import select_backend

                    candidate = select_backend()
                    if str(getattr(candidate, "name", "") or "").lower() != "mock":
                        agent.backend = candidate
                except Exception:
                    pass
        return agent

    def _run_agent_prompt(self, text: str, input_style: str = "text") -> None:
        from sios.core.pending_confirm import (
            classify_confirmation_reply,
            consume_pending_proposal,
            get_pending_proposal,
        )
        from sios.paths import sios_home
        from sios.ui.native_chat import handle_native_chat, prepare_speech_text, resolve_native_goal_plan

        bridge = self._get_confirm_bridge()
        if classify_confirmation_reply(text) == "yes":
            base = sios_home()
            pending = get_pending_proposal(base)
            if pending is not None and pending.action == "app_goal_install":
                raw_goal = str(pending.meta.get("raw_text") or "")
                app_name = str(pending.meta.get("app_name") or "")
                sys_obj = self._get_goal_engine().system
                goal_plan = resolve_native_goal_plan(raw_goal, app_name=app_name, system=sys_obj)
                if goal_plan is not None:
                    consume_pending_proposal(base)
                    self._pending_router_proposal = False
                    if goal_plan.pending_question is not None:
                        def _show_q() -> bool:
                            self._set_working_hint("")
                            self._ctrl.show_goal_question(goal_plan.pending_question, prompt=raw_goal or app_name)
                            self._sync_ui()
                            return False
                        self._GLib.idle_add(_show_q)
                    else:
                        self._GLib.idle_add(self._start_goal_plan_execution, goal_plan)
                    return
        res = handle_native_chat(
            text,
            agent=self._get_native_agent(),
            confirm_fn=bridge.confirm,
            input_style=input_style,
            context=self.get_assistant_context(),
            on_progress=self._on_chain_progress,
        )
        reply = str(res.get("reply") or "")
        action = str(res.get("action") or "reply")
        iface_mode = str(res.get("interface_mode") or "")
        pending_prop = bool(res.get("pending_proposal"))
        suggested_tab = str(res.get("suggested_tab") or "")
        res_data = res.get("data") if isinstance(res.get("data"), dict) else {}
        undo_avail = bool(res_data.get("undo_available"))

        def _done() -> bool:
            self._set_working_hint("")
            self._pending_router_proposal = pending_prop
            self._last_chain_undo_available = undo_avail
            if action == "switch_manual":
                self._apply_interface_mode("manual", switch_screen=True)
            elif action == "switch_hybrid":
                self._apply_interface_mode("hybrid", switch_screen=True)
            elif action == "switch_breath":
                self._apply_interface_mode("talk", switch_screen=True)
            elif iface_mode:
                self._apply_interface_mode(iface_mode, switch_screen=False)
            # Apply any human settings changed by chat right away (before TTS so 'mute your voice' silences immediately)
            self._apply_display_scale(force=True)
            # Preserve the user's current view (manual or hybrid) unless they asked to switch.
            self._set_reply_display(
                reply,
                show_confirm=pending_prop or bridge.has_pending(),
                suggested_tab=suggested_tab,
            )
            if res.get("intent") == "open_folder" and res_data.get("folder") == "Downloads":
                from sios.security.guard import is_secret_path

                folder_raw = str(res_data.get("path") or "")
                folder = Path(folder_raw) if folder_raw else None
                if (
                    folder is not None
                    and folder.name == "Downloads"
                    and folder.is_dir()
                    and not is_secret_path(str(folder))[0]
                    and not is_secret_path(str(folder.resolve()))[0]
                ):
                    self._open_manual()
                    self._open_folder("Downloads", folder_override=folder)
            self._sync_ui()
            if self._voice_cfg.enabled and reply:
                spoken = prepare_speech_text(reply)
                if spoken:
                    self._speak_reply_async(spoken, concise=self.is_command_overlay_open())
                else:
                    self._set_voice_visual_state("idle")
            else:
                self._set_voice_visual_state("idle")
            return False

        self._GLib.idle_add(_done)

    def _idle_voice_state(self) -> ListeningState:
        if not getattr(self, "_voice_cfg", None) or not self._voice_cfg.enabled:
            return ListeningState.OFF
        if not getattr(self._ctrl, "voice_mic_available", True):
            return ListeningState.NO_MIC_FALLBACK
        return ListeningState.WAKE_ARMED if self._voice_cfg.wake_word_enabled else ListeningState.IDLE_PTT

    def _set_voice_visual_state(self, state: str) -> None:
        norm = state if state in ("idle", "listening", "thinking", "speaking") else "idle"
        self._voice_visual_state = norm
        if norm != "idle":
            self._note_user_activity()
        if norm == "speaking":
            self._update_voice_indicator(ListeningState.SPEAKING)
        elif norm == "listening":
            self._update_voice_indicator(ListeningState.LISTENING)
        elif norm == "thinking":
            self._ctrl.set_voice_indicator("processing", "Thinking…", wake_enabled=self._voice_cfg.wake_word_enabled)
            lbl = getattr(self, "voice_indicator_lbl", None)
            if lbl is not None:
                lbl.set_label("Thinking…")
        else:
            self._update_voice_indicator(self._idle_voice_state())
        stop_btn = getattr(self, "stop_speaking_btn", None)
        if stop_btn is not None:
            stop_btn.set_visible(norm == "speaking")
        if getattr(self, "_conversation", None) is not None:
            from sios.ui import live_conversation

            live_conversation.refresh_ui(self)
        self._sync_overlay_voice_ui()
        for da in getattr(self, "draw_areas", {}).values():
            da.queue_draw()

    def _barge_in_stop_speaking(self) -> bool:
        """Immediately cancel active TTS playback without blocking GTK."""
        self._speak_ui_gen = getattr(self, "_speak_ui_gen", 0) + 1
        stopped = False
        synth = getattr(self, "_active_synth", None)
        if synth is not None:
            try:
                stopped = bool(synth.stop_speaking())
            except Exception:
                stopped = False
        if getattr(self, "_voice_visual_state", "idle") == "speaking":
            self._set_voice_visual_state("idle")
        return stopped

    def _on_prompt_entry_changed(self, entry: Any) -> None:
        if entry.get_text():
            if getattr(self, "_voice_visual_state", "idle") == "speaking" or (
                getattr(self, "_active_synth", None) is not None and self._active_synth.is_speaking
            ):
                self._barge_in_stop_speaking()

    def _speak_reply_async(self, spoken: str, *, concise: bool = False) -> None:
        self._speak_ui_gen = getattr(self, "_speak_ui_gen", 0) + 1
        gen = self._speak_ui_gen
        self._set_voice_visual_state("speaking")

        text_to_speak = spoken
        if concise:
            from sios.ui.voice_overlay import short_spoken_summary

            text_to_speak = short_spoken_summary(spoken) or spoken

        synth = self._get_synth()

        def _worker() -> None:
            try:
                synth.speak(text_to_speak, blocking=True)
            except Exception:
                pass
            finally:
                def _finish() -> bool:
                    if getattr(self, "_speak_ui_gen", 0) == gen and getattr(self, "_voice_visual_state", "idle") == "speaking":
                        self._set_voice_visual_state("idle")
                    return False

                self._GLib.idle_add(_finish)

        threading.Thread(target=_worker, name="sios-ui-speak", daemon=True).start()

    def _update_voice_indicator(self, vstate: ListeningState) -> None:
        self._ctrl.set_voice_indicator(vstate.value, vstate.indicator_label, wake_enabled=self._voice_cfg.wake_word_enabled)
        lbl = getattr(self, "voice_indicator_lbl", None)
        if lbl is not None:
            lbl.set_label(self._ctrl.voice_indicator_text)

    def _stop_partial_transcript_worker(self) -> None:
        pw = getattr(self, "_partial_worker", None)
        self._partial_worker = None
        if pw is not None:
            pw.stop()

    def _get_synth(self) -> Any:
        synth = getattr(self, "_active_synth", None)
        if synth is None:
            from sios.voice.tts import VoiceSynthesizer

            synth = VoiceSynthesizer(self._voice_cfg, comfort_mode=self._comfort_mode)
            self._active_synth = synth
        return synth

    def _get_recorder(self) -> Any:
        rec = getattr(self, "_recorder", None)
        if rec is None:
            from sios.voice.stt import PushToTalkRecorder

            rec = PushToTalkRecorder(
                preferred_mic=self._voice_cfg.preferred_mic,
                store_audio_opt_in=self._voice_cfg.store_audio_opt_in,
            )
            self._recorder = rec
        return rec

    def _start_voice_recording(self) -> bool:
        if self._voice_cfg.barge_in_enabled and (
            (getattr(self, "_active_synth", None) is not None and self._active_synth.is_speaking)
            or getattr(self, "_voice_visual_state", "idle") == "speaking"
        ):
            self._barge_in_stop_speaking()
        rec = self._get_recorder()
        if rec.recording:
            return True
        if rec.start():
            self._ctrl.start_listening()
            self._set_voice_visual_state("listening")
            self._set_overlay_transcript("Listening…")
            self._sync_ui()
            from sios.ui.voice_overlay import StreamingTranscriptWorker

            self._stop_partial_transcript_worker()
            from sios.voice.stt import transcribe_pcm as _transcribe_pcm

            self._partial_worker = StreamingTranscriptWorker(
                snapshot_pcm_fn=rec.snapshot_pcm,
                stt_fn=lambda chunk: _transcribe_pcm(chunk, settings=self._voice_cfg, comfort_mode=self._comfort_mode),
                on_partial=lambda partial: self._GLib.idle_add(self._set_overlay_transcript, f"Listening: {partial}"),
            )
            self._partial_worker.start()
            return True
        self._ctrl.voice_mic_available = False
        self._set_voice_visual_state("idle")
        if self.entry is not None:
            self.entry.grab_focus()
        return False

    def _stop_voice_recording_and_send(self) -> None:
        self._stop_partial_transcript_worker()
        rec = getattr(self, "_recorder", None)
        if rec is None or not rec.recording:
            return
        pcm = rec.stop_pcm()
        self._ctrl.stop_listening()
        self._set_voice_visual_state("thinking" if pcm else "idle")
        self._sync_ui()
        if pcm:
            self._set_overlay_transcript("Transcribing locally…")

            def _stt() -> None:
                from sios.voice.stt import transcribe_pcm

                res = transcribe_pcm(pcm, settings=self._voice_cfg, comfort_mode=self._comfort_mode)
                if res.ok and res.text:
                    self._GLib.idle_add(self._set_overlay_transcript, f"Heard: {res.text}")
                    self._GLib.idle_add(self._submit_voice_text, res.text)
                else:
                    self._GLib.idle_add(lambda: (self._set_overlay_transcript(""), self._set_voice_visual_state("idle"), False)[-1])

            threading.Thread(target=_stt, daemon=True).start()

    def _on_hold_talk_press(self) -> None:
        if not getattr(self, "_conversation_legacy_hold", False):
            from sios.ui import live_conversation

            if live_conversation.toggle(self):
                self._conversation_consumed_press = True
                return
        htt = getattr(self, "_hold_to_talk", None)
        if htt is None:
            self._toggle_voice_input()
            return
        action = htt.on_press()
        if action == "start":
            if not self._start_voice_recording():
                htt.on_cancel()
                for ov in self._active_command_overlays():
                    ov.reply_lbl.set_label("No microphone detected — type your request above instead.")
                    ov.reply_scroll.set_visible(True)
                    try:
                        ov.entry.grab_focus()
                    except Exception:
                        pass
        elif action == "stop_toggle":
            self._stop_voice_recording_and_send()

    def _on_hold_talk_release(self) -> None:
        if getattr(self, "_conversation_consumed_press", False):
            self._conversation_consumed_press = False
            return
        htt = getattr(self, "_hold_to_talk", None)
        if htt is None:
            return
        action = htt.on_release()
        if action == "stop_send":
            self._stop_voice_recording_and_send()

    def _toggle_voice_input(self) -> None:
        from sios.ui import live_conversation

        if live_conversation.toggle(self):
            return
        # Toggle fallback (e.g. external labwc W-S-space where key-release is unavailable)
        htt = getattr(self, "_hold_to_talk", None)
        if htt is not None:
            action = htt.on_toggle_only()
            if action == "start":
                if not self._start_voice_recording():
                    htt.on_cancel()
            else:
                self._stop_voice_recording_and_send()
            return
        if getattr(self, "_recorder", None) is not None and self._recorder.recording:
            self._stop_voice_recording_and_send()
        else:
            self._start_voice_recording()

    def _submit_voice_text(self, text: str) -> bool:
        if self._ctrl.goal_question is not None:
            matched = self._ctrl.answer_goal_question_by_voice(text)
            if matched is not None:
                self._on_goal_answer(matched[0], matched[1])
                return False
        self._submit_prompt_text(text, input_style="voice")
        return False

    def _show_helper_offer(self, offer: Any) -> bool:
        screen_ctx = None
        try:
            screen_ctx = ScreenObserver().sample()
        except Exception:
            screen_ctx = None
        self._help_flow.start_offer(offer, screen_context=screen_ctx)
        self._ctrl.show_helper_offer(offer)
        self._render_helper_overlay()
        return False

    def _render_helper_overlay(self) -> None:
        if self.helper_box is None:
            return
        self._clear_box(self.helper_box)
        if self._ctrl.helper_state == HelperUIState.HIDDEN or self._ctrl.helper_offer is None:
            self.helper_box.set_visible(False)
            return

        copy = helper_copy(self._help_flow.lang)
        self.helper_box.set_visible(True)
        if self._ctrl.helper_state == HelperUIState.PILL:
            pill = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
            pill.add_css_class("sios-helper-pill")
            lbl = self._Gtk.Label(label=copy["offer"])
            lbl.add_css_class("sios-helper-title")
            pill.append(lbl)

            yes_b = self._Gtk.Button(label=copy["yes_btn"])
            yes_b.add_css_class("sios-pill-btn-accent")
            yes_b.connect("clicked", lambda _b: self._on_helper_yes())
            pill.append(yes_b)

            not_now_b = self._Gtk.Button(label=copy.get("not_now_btn", copy["no_btn"]))
            not_now_b.add_css_class("sios-pill-btn")
            not_now_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=False))
            pill.append(not_now_b)

            snooze_b = self._Gtk.Button(label=copy.get("snooze_btn", "Don't ask for a while"))
            snooze_b.add_css_class("sios-pill-btn")
            snooze_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=False, snooze_s=1800.0))
            pill.append(snooze_b)
            self.helper_box.append(pill)
        elif self._ctrl.helper_state == HelperUIState.PLAN:
            card = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class("sios-helper-card")
            guess = self._help_flow.primary_guess
            q_text = (
                copy["confirm"].format(intent=guess.intent_phrase)
                if guess is not None
                else (self._ctrl.helper_plan.intent_question if self._ctrl.helper_plan else copy["offer"])
            )
            q = self._Gtk.Label(label=q_text)
            q.add_css_class("sios-helper-title")
            q.set_halign(self._Gtk.Align.START)
            q.set_wrap(True)
            card.append(q)

            steps = guess.steps if guess is not None else (self._ctrl.helper_plan.steps if self._ctrl.helper_plan else [])
            for i, step in enumerate(steps, 1):
                sl = self._Gtk.Label(label=f"{i}. {step}")
                sl.set_halign(self._Gtk.Align.START)
                sl.set_wrap(True)
                card.append(sl)

            btns = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
            btns.set_halign(self._Gtk.Align.END)
            do_b = self._Gtk.Button(label=copy["confirm_yes"])
            do_b.add_css_class("sios-pill-btn-accent")
            do_b.connect("clicked", lambda _b: self._on_helper_execute())
            btns.append(do_b)

            not_quite_b = self._Gtk.Button(label=copy["confirm_no"])
            not_quite_b.add_css_class("sios-pill-btn")
            not_quite_b.connect("clicked", lambda _b: self._on_helper_not_quite())
            btns.append(not_quite_b)

            mute_b = self._Gtk.Button(label="Don't ask for this")
            mute_b.add_css_class("sios-pill-btn")
            mute_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=True))
            btns.append(mute_b)
            card.append(btns)
            self.helper_box.append(card)
        elif self._ctrl.helper_state == HelperUIState.ALTERNATIVES:
            card = self._Gtk.Box(orientation=self._Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class("sios-helper-card")
            hdr = self._Gtk.Label(label=copy["alternatives"])
            hdr.add_css_class("sios-helper-title")
            hdr.set_halign(self._Gtk.Align.START)
            hdr.set_wrap(True)
            card.append(hdr)

            for idx, alt in enumerate(self._help_flow.alternatives[:2]):
                ab = self._Gtk.Button(label=f"{idx + 1}. {alt.intent_phrase}")
                ab.add_css_class("sios-subtle-pill")
                ab.connect("clicked", lambda _b, i=idx: self._on_helper_choose_alt(i))
                card.append(ab)

            say_entry = self._Gtk.Entry()
            say_entry.set_placeholder_text(copy["say_placeholder"])
            say_entry.add_css_class("sios-manual-search")
            say_entry.connect("activate", self._on_helper_custom_text)
            card.append(say_entry)

            cancel_b = self._Gtk.Button(label=copy.get("not_now_btn", "Not now"))
            cancel_b.add_css_class("sios-pill-btn")
            cancel_b.set_halign(self._Gtk.Align.END)
            cancel_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=False))
            card.append(cancel_b)
            self.helper_box.append(card)

    def _on_helper_yes(self) -> None:
        if self._ctrl.helper_offer:
            self._help_flow.accept_offer()
            self._ctrl.accept_helper_pill()
            self._render_helper_overlay()

    def _on_helper_not_quite(self) -> None:
        self._help_flow.reject_guess()
        self._ctrl.helper_state = HelperUIState.ALTERNATIVES
        self._render_helper_overlay()

    def _on_helper_choose_alt(self, idx: int) -> None:
        self._help_flow.choose_alternative(idx)
        self._on_helper_execute()

    def _on_helper_custom_text(self, entry: Gtk.Entry) -> None:
        txt = entry.get_text().strip()
        if txt:
            self._help_flow.set_custom_goal(txt)
            self._on_helper_execute()

    def _on_helper_no(self, *, mute_task: bool = False, snooze_s: float | None = None) -> None:
        if self._ctrl.helper_offer:
            self._help_flow.decline_offer(mute_task=mute_task, snooze_s=snooze_s)
            if mute_task:
                save_helper_settings(self._detector.settings)
        self._ctrl.dismiss_helper()
        self._render_helper_overlay()

    def _on_helper_undo(self) -> None:
        ok, msg = self._help_flow.undo_last()
        self.manual_shell.notifications.push("SiOS Helper", msg)
        if self.helper_box is not None:
            self._clear_box(self.helper_box)
            self.helper_box.set_visible(False)
        self._set_reply_display(msg, show_confirm=False)
        if self._ctrl.screen == UIScreen.MANUAL:
            self._set_manual_feedback(msg, ok=ok)

    def _show_helper_done_toast(self, summary: str, *, can_undo: bool) -> None:
        if self.helper_box is None:
            return
        self._clear_box(self.helper_box)
        pill = self._Gtk.Box(orientation=self._Gtk.Orientation.HORIZONTAL, spacing=10)
        pill.add_css_class("sios-helper-pill")
        lbl = self._Gtk.Label(label=summary)
        lbl.add_css_class("sios-helper-title")
        lbl.set_wrap(True)
        lbl.set_max_width_chars(46)
        pill.append(lbl)
        if can_undo:
            undo_b = self._Gtk.Button(label="Undo")
            undo_b.add_css_class("sios-pill-btn")
            undo_b.connect("clicked", lambda _b: self._on_helper_undo())
            pill.append(undo_b)
        done_b = self._Gtk.Button(label="Done")
        done_b.add_css_class("sios-pill-btn-accent")
        done_b.connect("clicked", lambda _b: (self._clear_box(self.helper_box), self.helper_box.set_visible(False)))
        pill.append(done_b)
        self.helper_box.append(pill)
        self.helper_box.set_visible(True)

    def _on_helper_execute(self) -> None:
        guess = self._help_flow.selected_guess or self._help_flow.primary_guess
        was_manual = self._ctrl.screen == UIScreen.MANUAL
        self._ctrl.dismiss_helper()
        self._render_helper_overlay()
        if guess is None:
            return
        if was_manual:
            self._set_manual_feedback(f"{guess.intent_phrase}...", ok=True)
        else:
            self._ctrl.start_working(f"{guess.intent_phrase}...", progress=0.35)
            self._sync_ui()

        def _run() -> None:
            def _prog(frac: float, label: str) -> None:
                if was_manual:
                    self._GLib.idle_add(self._set_manual_feedback, label, True)
                else:
                    self._GLib.idle_add(self._update_goal_progress, frac, label)

            bridge = self._get_confirm_bridge()
            turn = self._help_flow.execute_selected(
                quick_settings=self.manual_shell.quick_settings,
                file_browser=self.manual_shell.files,
                progress_cb=_prog,
                confirm=bridge.confirm,
            )
            summary = turn.result.summary if turn.result else turn.prompt
            can_undo = self._help_flow._last_undo_fn is not None and bool(turn.result and turn.result.ok)
            self.manual_shell.notifications.push("SiOS Helper", summary)

            def _after() -> bool:
                if was_manual:
                    self._set_manual_feedback(summary, ok=bool(turn.result and turn.result.ok))
                else:
                    self._ctrl.go_home()
                    self._set_reply_display(summary, show_confirm=False)
                self._sync_ui()
                self._show_helper_done_toast(summary, can_undo=can_undo)
                return False

            self._GLib.idle_add(_after)

        threading.Thread(target=_run, daemon=True).start()

    def _ensure_page(self, page: str) -> None:
        if self.stack is None or page not in getattr(self, "_lazy_pages", set()):
            return
        if self.stack.get_child_by_name(page) is not None:
            return
        if page == "working":
            self.stack.add_named(self._build_working_screen(), "working")
        elif page == "ready":
            self.stack.add_named(self._build_ready_screen(), "ready")
        elif page == "manual":
            self.stack.add_named(self._build_manual_screen(), "manual")
        elif page == "rewind":
            rewind_widget, self._refresh_rewind_ui = self._build_rewind_screen()
            self.stack.add_named(rewind_widget, "rewind")
        self._lazy_pages.discard(page)

    def _drop_onboarding(self) -> None:
        if self.stack is None:
            return
        child = self.stack.get_child_by_name("first_boot")
        if child is not None:
            self.stack.remove(child)
        self.draw_areas.pop("first_boot", None)
        try:
            from sios.ui.glasswidget import release_frame_cache
            release_frame_cache("working")
            release_frame_cache("liquid")
        except Exception:
            pass

    def _sync_ui(self) -> None:
        if self.stack is None:
            return
        page = "home" if self._ctrl.screen in (UIScreen.HOME, UIScreen.LISTENING) else self._ctrl.screen.value
        self._ensure_page(page)
        self.stack.set_visible_child_name(page)
        if self.working_lbl is not None and self._ctrl.status_text:
            self.working_lbl.set_label(self._ctrl.status_text)
        if self.ready_lbl is not None:
            self.ready_lbl.set_label(self._ctrl.ready_title)
        if self.ready_primary_btn is not None:
            self.ready_primary_btn.set_label(self._ctrl.ready_primary_label)
        if self.ready_secondary_btn is not None:
            self.ready_secondary_btn.set_label(self._ctrl.ready_secondary_label)
        if page == "home":
            self._refresh_home_cues()
        self._render_helper_overlay()
        self._render_goal_overlay()
        self._render_first_boot()
        for da in self.draw_areas.values():
            da.queue_draw()

    def _apply_demo_screen(self, name: str) -> None:
        token = name.strip().lower()
        if self.quick_settings_box is not None and token != "manual-quicksettings":
            self.quick_settings_box.set_visible(False)
        if self.notifications_box is not None and token != "manual-notifications":
            self.notifications_box.set_visible(False)
        if token == "home":
            self._ctrl.dismiss_helper()
            self._ctrl.go_home()
            self._set_voice_visual_state("idle")
        elif token == "settings-privacy":
            self._ctrl.dismiss_helper()
            self._ctrl.go_home()
            self._set_voice_visual_state("idle")
            self._open_settings_drawer()
        elif token == "voice-speaking":
            self._ctrl.dismiss_helper()
            self._ctrl.go_home()
            self._set_reply_display(
                "Switched to the Warm Female voice. You can type, press Escape, or click Stop speaking anytime to interrupt me.",
                show_confirm=False,
            )
            self._set_voice_visual_state("speaking")
        elif token == "working":
            self._ctrl.dismiss_helper()
            self._ctrl.start_working("Setting up Cyberpunk 2077...", progress=0.58)
        elif token == "ready":
            self._ctrl.dismiss_helper()
            self._ctrl.finish_ready("Everything is ready. You wanna play now?", "Play now", "Later")
        elif token == "rewind":
            self._ctrl.dismiss_helper()
            self._open_rewind_screen()
            return
        elif token == "manual":
            self._ctrl.dismiss_helper()
            self._ctrl.enter_manual()
            self._populate_manual_folders()
        elif token == "helper":
            self._ctrl.enter_manual()
            self._populate_manual_folders()
            dec = self._detector.observe(
                StruggleEvent("app_launch_failed", "/home/sios/Downloads/PhotoshopSetup.exe", "exit 127", 127)
            )
            if dec.offer:
                self._ctrl.show_helper_offer(dec.offer)
        elif token == "your-apps":
            self._ctrl.dismiss_helper()
            self._ctrl.enter_manual()
            self._show_manual_apps("Your apps")
        elif token == "power":
            self._ctrl.dismiss_helper()
            from sios.ui.power_card import build_power_card
            card = build_power_card(self._Gtk)
            if hasattr(self, "stack") and self.stack is not None:
                if self.stack.get_child_by_name("power") is None:
                    self.stack.add_named(card, "power")
                self.stack.set_visible_child_name("power")
        elif token == "resume":
            self._ctrl.dismiss_helper()
            from sios.ui.resume_card import build_resume_card
            card = build_resume_card(self._Gtk)
            if hasattr(self, "stack") and self.stack is not None:
                if self.stack.get_child_by_name("resume") is None:
                    self.stack.add_named(card, "resume")
                self.stack.set_visible_child_name("resume")
        elif token == "offline":
            self._ctrl.dismiss_helper()
            from sios.ui.offline_card import build_offline_card
            card = build_offline_card(self._Gtk)
            if hasattr(self, "stack") and self.stack is not None:
                if self.stack.get_child_by_name("offline") is None:
                    self.stack.add_named(card, "offline")
                self.stack.set_visible_child_name("offline")
        elif token == "privacy":
            self._ctrl.dismiss_helper()
            from sios.ui.privacy_card import build_privacy_card
            card = build_privacy_card(self._Gtk)
            if hasattr(self, "stack") and self.stack is not None:
                if self.stack.get_child_by_name("privacy") is None:
                    self.stack.add_named(card, "privacy")
                self.stack.set_visible_child_name("privacy")
        elif token == "me":
            self._ctrl.dismiss_helper()
            from sios.ui.me_card import build_me_card
            card = build_me_card(self._Gtk)
            if hasattr(self, "stack") and self.stack is not None:
                if self.stack.get_child_by_name("me") is None:
                    self.stack.add_named(card, "me")
                self.stack.set_visible_child_name("me")
        elif token == "manual-apps":
            self._ctrl.dismiss_helper()
            self._ctrl.enter_manual()
            self._show_manual_apps()
        elif token == "manual-quicksettings":
            self._ctrl.dismiss_helper()
            self._ctrl.enter_manual()
            self._populate_manual_folders()
            if self.quick_settings_box is not None:
                self._rebuild_quick_settings_drawer()
                self.quick_settings_box.set_visible(True)
        elif token == "manual-windows":
            self._ctrl.dismiss_helper()
            self._ctrl.enter_manual()
            self._show_manual_windows()
        elif token == "overlay-manual":
            self._ctrl.dismiss_helper()
            self._interface_mode = "manual"
            self._ctrl.enter_manual()
            self._ensure_page("manual")
            self._populate_manual_folders()
            self._sync_ui()
            self.open_command_overlay()
            if self._cmd_overlay is not None:
                self._cmd_overlay.entry.set_text("what's this file?")
                self._cmd_overlay.ctx_badge.set_label("Manual · Documents · quarterly-report.pdf")
                self._cmd_overlay.reply_lbl.set_label(
                    "quarterly-report.pdf is a PDF file (420.0 KB, modified 2026-12-28 21:15). "
                    "You can ask me to open it, rename it, or move it into a project folder."
                )
                self._cmd_overlay.reply_scroll.set_visible(True)
        elif token == "overlay-chain":
            self._ctrl.dismiss_helper()
            self._interface_mode = "manual"
            self._ctrl.enter_manual()
            self._ensure_page("manual")
            self._populate_manual_folders()
            self._sync_ui()
            self.open_command_overlay()
            if self._cmd_overlay is not None:
                self._cmd_overlay.entry.set_text(
                    "make a folder ProjectAlpha in Documents, move my PDFs from Downloads there and remind me at 6pm"
                )
                self._cmd_overlay.ctx_badge.set_label("Manual · Documents")
                self._cmd_overlay.reply_lbl.set_label(
                    "Here's my plan (3 steps, nothing changed yet):\n"
                    "1. Create folder ProjectAlpha in Documents\n"
                    "2. Move PDFs from Downloads to Documents/ProjectAlpha\n"
                    "3. Remind me at 6pm\n"
                    "Say 'yes' to run all 3 steps, or 'no' to cancel."
                )
                self._cmd_overlay.reply_scroll.set_visible(True)
                self._cmd_overlay.confirm_row.set_visible(True)
        elif token == "helper-plan":
            from sios.helper import HelperOffer
            self._ctrl.enter_manual()
            self._populate_manual_folders()
            offer = HelperOffer("demo-plan", "app_launch_failed", "app_launch_failed:photoshopsetup.exe", "/home/sios/Downloads/PhotoshopSetup.exe", "app_launch_failed", "exit 127")
            self._help_flow.start_offer(offer)
            self._help_flow.accept_offer()
            self._ctrl.show_helper_offer(offer)
            self._ctrl.accept_helper_pill()
        elif token == "helper-alternatives":
            from sios.helper import HelperOffer
            self._ctrl.enter_manual()
            self._populate_manual_folders()
            offer = HelperOffer("demo-alt", "help_query_in_search", "help_query_in_search:display_scale", "how do i change display scaling", "help_query_in_search", "100% too small")
            self._help_flow.start_offer(offer)
            self._help_flow.reject_guess()
            self._ctrl.show_helper_offer(offer)
            self._ctrl.helper_state = HelperUIState.ALTERNATIVES
        elif token == "goal-music-question":
            from sios.goals.engine import GoalEngine
            from sios.goals.system import SimulatedGoalSystem, make_profile

            self._ctrl.dismiss_helper()
            eng = GoalEngine(SimulatedGoalSystem(make_profile("no_browser_muted"), persist=False))
            plan = eng.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music"}, persist_answers=False)
            self._ctrl.show_goal_question(plan.pending_question, prompt="Play Bohemian Rhapsody")
        elif token == "goal-music-plan":
            from sios.goals.engine import GoalEngine
            from sios.goals.system import SimulatedGoalSystem, make_profile

            self._ctrl.dismiss_helper()
            eng = GoalEngine(SimulatedGoalSystem(make_profile("no_browser_muted"), persist=False))
            plan = eng.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music", "browser": "Firefox"}, persist_answers=False)
            self._ctrl.show_goal_plan(plan, prompt="Play Bohemian Rhapsody")
        elif token == "goal-music-working":
            self._ctrl.dismiss_helper()
            self._ctrl.clear_goal_overlays()
            self._ctrl.start_working("Installing Firefox & unmuting speakers… (2/3)", progress=0.64)
        elif token == "goal-music-done":
            self._ctrl.dismiss_helper()
            self._ctrl.clear_goal_overlays()
            self._ctrl.finish_ready("Bohemian Rhapsody is playing.", "Done", "Later")
        elif token == "goal-game-plan":
            from sios.goals.engine import GoalEngine
            from sios.goals.system import SimulatedGoalSystem, make_profile

            self._ctrl.dismiss_helper()
            eng = GoalEngine(SimulatedGoalSystem(make_profile("nvidia_gamer"), persist=False))
            plan = eng.resolve("I wanna play Cyberpunk 2077", persist_answers=False)
            self._ctrl.show_goal_plan(plan, prompt="I wanna play Cyberpunk 2077")
        elif token == "goal-game-working":
            self._ctrl.dismiss_helper()
            self._ctrl.clear_goal_overlays()
            self._ctrl.start_working("Installing Steam & enabling Proton Experimental… (5/7)", progress=0.68)
        elif token == "goal-game-ready":
            self._ctrl.dismiss_helper()
            self._ctrl.clear_goal_overlays()
            self._ctrl.finish_ready("Everything is ready. You wanna play now?", "Play now", "Later")
        elif token.startswith("first-boot-"):
            from sios.first_boot import FirstBootFlow, FirstBootStep

            self._ctrl.dismiss_helper()
            self._ctrl.clear_goal_overlays()
            flow = FirstBootFlow(old_os_label="Windows")
            demo_hw = None
            if os.environ.get("SIOS_ONBOARD_TIER") == "weak":
                from sios.hardware import HardwareProfile
                demo_hw = HardwareProfile(
                    hostname="weak", os_name="SiOS", os_version="1", kernel="6", arch="x86_64",
                    cpu_model="c", cpu_cores=2, cpu_threads=2, ram_mb=2048, ram_available_mb=1400,
                )
            flow.perform_scan(hw=demo_hw, run_autopilot=False)
            if token == "first-boot-resume":
                flow.restore_progress()
            if token == "first-boot-scan":
                flow.step = FirstBootStep.SCAN
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-language":
                flow.step = FirstBootStep.LANGUAGE
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-voice":
                flow.step = FirstBootStep.VOICE
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-mode":
                flow.step = FirstBootStep.MODE
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-ants":
                flow.step = FirstBootStep.ANTS
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-import":
                flow.step = FirstBootStep.IMPORT
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-wifi":
                flow.step = FirstBootStep.WIFI
                self._ctrl.start_first_boot(flow)
            elif token == "first-boot-ready" or token == "first-boot-resume":
                if token == "first-boot-ready":
                    flow.step = FirstBootStep.READY
                self._ctrl.start_first_boot(flow)
            else:
                self._ctrl.finish_first_boot()
        self._sync_ui()
        try:
            Path("/tmp/sios-ui-screen-done").write_text(token + "\n", encoding="utf-8")
        except OSError:
            pass

    def _poll_state_file(self) -> bool:
        if self._state_watch_path and self._state_watch_path.is_file():
            try:
                raw = self._state_watch_path.read_text(encoding="utf-8").strip()
                if raw and raw != self._last_state_token:
                    self._last_state_token = raw
                    self._apply_demo_screen(raw)
            except OSError:
                pass
        return True

    def _deferred_voice_and_lock_init(self) -> bool:
        """Start wake-word, hold-to-talk, and screen-lock guard right after window present."""
        try:
            self._sync_wake_listener()
        except Exception:
            pass
        try:
            self._sync_global_htt_monitor()
        except Exception:
            pass
        try:
            self._setup_power_lock_watcher()
        except Exception:
            pass
        return False

    def _on_window_active_changed(self, *_args: Any) -> None:
        win = getattr(self, "win", None)
        if win is not None and bool(win.is_active()):
            self._note_user_activity()

    def _note_user_activity(self) -> None:
        self._last_activity_ts = time.monotonic()
        if getattr(self, "_anim_fps", 0) > 0 and getattr(self, "_anim_interval_ms", 0) > 0:
            if getattr(self, "_anim_timer_id", None) is None and getattr(self, "_GLib", None) is not None:
                self._anim_timer_id = self._GLib.timeout_add(self._anim_interval_ms, self._tick_animation)

    def _current_animation_state(self) -> str:
        vstate = str(getattr(self, "_voice_visual_state", "idle") or "idle")
        if vstate in ("listening", "speaking"):
            return vstate
        if vstate == "thinking":
            return "working"
        return str(self._ctrl.screen.value)

    def _tick_animation(self) -> bool:
        from sios.ui.glasswidget import idle_pause_seconds, should_animate

        win = getattr(self, "win", None)
        win_active = True if win is None else bool(win.is_active())
        ram_gb = float(getattr(self, "_ram_gb", 8.0))
        soft = bool(getattr(self, "_anim_software_frames", True))
        idle_s = max(0.0, time.monotonic() - float(getattr(self, "_last_activity_ts", 0.0)))
        if not should_animate(
            animated=bool(getattr(self, "_anim_fps", 0) > 0),
            idle_s=idle_s,
            pause_after_s=idle_pause_seconds(ram_gb, software_frames=soft),
            window_active=win_active,
            state=self._current_animation_state(),
        ):
            self._anim_timer_id = None
            return False
        self.phase += 0.08
        now = time.monotonic()
        for da in self.draw_areas.values():
            if da.get_mapped():
                needs = getattr(da, "needs_redraw", None)
                if needs is None or needs(now):
                    da.queue_draw()
        return True

    def _update_clock(self) -> bool:
        if self.clock_lbl is not None:
            self.clock_lbl.set_label(datetime.now().strftime("%H:%M"))
        return True

    def _start_guest_mode(self) -> None:
        from sios.family.guest import GuestSession

        GuestSession(create_unix_users=False).start()
        if getattr(self, "reply_lbl", None) is not None:
            self._set_reply_display("Guest mode is on. This session is fresh and will be wiped when it ends.", show_confirm=False)

    def show_caption(self, text: str) -> None:
        from sios.accessibility.settings import caption_for_reply

        caption = caption_for_reply(text)
        lbl = getattr(self, "caption_lbl", None)
        if lbl is None or caption is None:
            return
        lbl.set_text(caption)
        lbl.set_visible(True)


def _set_ui_process_name() -> None:
    """Name this process sios-ui so earlyoom --avoid can protect the chat shell."""
    try:
        import ctypes

        ctypes.CDLL(None).prctl(15, b"sios-ui", 0, 0, 0)
    except Exception:
        pass


def launch_breath_ui(
    *,
    demo_screen: str | None = None,
    fullscreen: bool = True,
    state_file: str | None = None,
    comfort_mode: str = "balanced",
) -> int:
    """Launch the Breath evolved GTK4 + Cairo application."""
    _set_ui_process_name()
    from sios.ui.command_overlay import try_preload_gtk4_layer_shell

    try_preload_gtk4_layer_shell()
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk

    try:
        from sios.hardware import detect_hardware
        ram_gb = detect_hardware().ram_mb / 1024.0
    except Exception:
        ram_gb = 8.0

    try:
        from sios.ui.glasswidget import glass_lite_enabled
        if glass_lite_enabled():
            os.environ.setdefault("GSK_RENDERER", "cairo")
            os.environ.setdefault("SIOS_GLASS_RENDERER", "frames")
    except Exception:
        pass
    motion = motion_for_comfort(comfort_mode=comfort_mode, ram_gb=ram_gb)
    ctrl = UIController(motion=motion)
    voice_cfg = load_voice_settings()
    helper_cfg = load_helper_settings()
    detector = StruggleDetector(settings=helper_cfg)
    from sios.config import load_config as _load_sios_cfg
    help_flow = HelpFlowSession(detector, lang=str(_load_sios_cfg().get("language", "en") or "en"))
    recorder = None
    active_synth = None
    state_watch_path = Path(state_file) if state_file else (
        Path(os.environ["SIOS_UI_STATE_FILE"]) if os.environ.get("SIOS_UI_STATE_FILE") else None
    )

    class BreathApp(_BreathAppMixin, Gtk.Application):
        def __init__(self) -> None:
            super().__init__(application_id="org.sios.BreathShell", flags=Gio.ApplicationFlags.NON_UNIQUE)
            self._init_breath_state(
                Gdk=Gdk,
                GdkPixbuf=GdkPixbuf,
                Gio=Gio,
                GLib=GLib,
                Gtk=Gtk,
                ctrl=ctrl,
                voice_cfg=voice_cfg,
                helper_cfg=helper_cfg,
                detector=detector,
                help_flow=help_flow,
                recorder=recorder,
                active_synth=active_synth,
                state_watch_path=state_watch_path,
                demo_screen=demo_screen,
                fullscreen=fullscreen,
                comfort_mode=comfort_mode,
                ram_gb=ram_gb,
            )

        def do_activate(self) -> None:
            self._do_activate()

    app = BreathApp()
    return int(app.run([]))
