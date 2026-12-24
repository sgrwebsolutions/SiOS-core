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
    StruggleDetector,
    StruggleEvent,
    execute_plan,
    load_helper_settings,
    save_helper_settings,
)
from sios.ui.icons import FILE_ICONS, FOLDER_ICONS, file_icon_path, folder_icon_path
from sios.ui.glasswidget import GlassFormView, resolve_renderer
from sios.ui.state import (
    ComfortMotion,
    HelperUIState,
    UIController,
    UIScreen,
    fps_for_motion,
    motion_for_comfort,
)
from sios.voice import (
    VoiceSettings,
    VoiceSynthesizer,
    load_voice_settings,
    save_voice_settings,
    transcribe_wav,
)
from sios.voice.stt import PushToTalkRecorder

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
  background: rgba(255, 255, 255, 0.90);
  border: 1.5px solid rgba(255, 255, 255, 0.98);
  border-radius: 24px;
  box-shadow: 0 18px 40px rgba(84, 92, 130, 0.16);
  padding: 18px 24px;
  min-width: 460px;
}

.sios-subtle-pill {
  background: rgba(255, 255, 255, 0.64);
  border: 1px solid rgba(255, 255, 255, 0.92);
  border-radius: 22px;
  color: #4b4f63;
  font-size: 14px;
  padding: 7px 16px;
}

.sios-reply-box {
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(255, 255, 255, 0.92);
  border-radius: 20px;
  padding: 12px 20px;
  font-size: 15px;
  color: #36394a;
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


def launch_breath_ui(
    *,
    demo_screen: str | None = None,
    fullscreen: bool = True,
    state_file: str | None = None,
    comfort_mode: str = "balanced",
) -> int:
    """Launch the Breath evolved GTK4 + Cairo application."""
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

    motion = motion_for_comfort(comfort_mode=comfort_mode, ram_gb=ram_gb)
    ctrl = UIController(motion=motion)
    voice_cfg = load_voice_settings()
    helper_cfg = load_helper_settings()
    detector = StruggleDetector(settings=helper_cfg)
    recorder = PushToTalkRecorder()
    state_watch_path = Path(state_file) if state_file else (
        Path(os.environ["SIOS_UI_STATE_FILE"]) if os.environ.get("SIOS_UI_STATE_FILE") else None
    )

    class BreathApp(Gtk.Application):
        def __init__(self) -> None:
            super().__init__(application_id="org.sios.BreathShell", flags=Gio.ApplicationFlags.NON_UNIQUE)
            self.phase = 0.0
            self.win: Gtk.ApplicationWindow | None = None
            self.stack: Gtk.Stack | None = None
            self.draw_areas: dict[str, Any] = {}
            self.glass_renderer = resolve_renderer()
            self.clock_lbl: Gtk.Label | None = None
            self.entry: Gtk.Entry | None = None
            self.reply_lbl: Gtk.Label | None = None
            self.working_lbl: Gtk.Label | None = None
            self.ready_lbl: Gtk.Label | None = None
            self.manual_body: Gtk.Box | None = None
            self.helper_box: Gtk.Box | None = None
            self.settings_box: Gtk.Box | None = None
            self._last_state_token = ""

        def do_activate(self) -> None:
            provider = Gtk.CssProvider()
            provider.load_from_data(BREATH_CSS.encode("utf-8"))
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

            win = Gtk.ApplicationWindow(application=self)
            win.set_title("SiOS")
            win.add_css_class("sios-window")
            win.set_default_size(1280, 720)
            if fullscreen:
                win.fullscreen()
            self.win = win

            overlay = Gtk.Overlay()
            win.set_child(overlay)

            stack = Gtk.Stack()
            stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            stack.set_transition_duration(180 if ctrl.motion != ComfortMotion.MINIMAL else 0)
            overlay.set_child(stack)
            self.stack = stack

            stack.add_named(self._build_home_screen(), "home")
            stack.add_named(self._build_working_screen(), "working")
            stack.add_named(self._build_ready_screen(), "ready")
            stack.add_named(self._build_manual_screen(), "manual")

            # Floating non-modal "Need a hand?" container at bottom center
            self.helper_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.helper_box.set_halign(Gtk.Align.CENTER)
            self.helper_box.set_valign(Gtk.Align.END)
            self.helper_box.set_margin_bottom(26)
            self.helper_box.set_visible(False)
            overlay.add_overlay(self.helper_box)

            # Floating settings drawer (top-left/bottom-right)
            self.settings_box = self._build_settings_drawer()
            self.settings_box.set_halign(Gtk.Align.END)
            self.settings_box.set_valign(Gtk.Align.END)
            self.settings_box.set_margin_end(28)
            self.settings_box.set_margin_bottom(78)
            self.settings_box.set_visible(False)
            overlay.add_overlay(self.settings_box)

            # Apply initial demo screen if requested
            if demo_screen:
                self._apply_demo_screen(demo_screen)
            else:
                self._sync_ui()

            # Animation timer scaled by comfort budget (0 fps = no timer in minimal mode!)
            fps = fps_for_motion(ctrl.motion)
            if fps > 0:
                GLib.timeout_add(int(1000 / fps), self._tick_animation)

            # Clock update every 15s
            GLib.timeout_add_seconds(15, self._update_clock)

            # Optional state-file watcher for automated QEMU screenshot verification
            if state_watch_path is not None:
                GLib.timeout_add(250, self._poll_state_file)

            win.present()
            try:
                Path("/tmp/sios-ui-ready").write_text("ready\n", encoding="utf-8")
            except OSError:
                pass

        def _make_lightform_area(self, key: str, w: int, h: int, state_override: str | None = None) -> Gtk.Widget:
            form = {"working": "working", "ready": "ready"}.get(key, "home")

            def _state() -> tuple[str, float]:
                st = state_override or (
                    "listening" if ctrl.screen == UIScreen.LISTENING else ctrl.screen.value
                )
                if st == "mini":
                    st = "home"
                return st, ctrl.progress

            view = GlassFormView(
                Gtk,
                form=form,
                width=w,
                height=h,
                renderer=self.glass_renderer,
                animated=ctrl.motion != ComfortMotion.MINIMAL,
                state_getter=_state,
            )
            self.draw_areas[key] = view
            return view.widget

        def _make_svg_picture(self, path: Path, size: int = 62) -> Gtk.Image:
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)
                img = Gtk.Image.new_from_pixbuf(pb)
            except Exception:
                img = Gtk.Image.new_from_icon_name("folder")
            img.set_pixel_size(size)
            return img

        def _build_home_screen(self) -> Gtk.Widget:
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

            self.clock_lbl = Gtk.Label(label=datetime.now().strftime("%H:%M"))
            self.clock_lbl.add_css_class("sios-clock")
            self.clock_lbl.set_halign(Gtk.Align.CENTER)
            root.append(self.clock_lbl)

            center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
            center.set_vexpand(True)
            center.set_valign(Gtk.Align.CENTER)
            center.set_halign(Gtk.Align.CENTER)

            # Interactive pebble (click to toggle push-to-talk)
            pebble_btn = Gtk.Button()
            pebble_btn.set_has_frame(False)
            pebble_btn.set_child(self._make_lightform_area("home", 740, 620))
            pebble_btn.connect("clicked", lambda _b: self._toggle_voice_input())
            center.append(pebble_btn)

            # Main frosted glass bar
            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            bar.add_css_class("sios-glass-bar")
            bar.set_halign(Gtk.Align.CENTER)

            entry = Gtk.Entry()
            entry.add_css_class("sios-entry")
            entry.set_placeholder_text(ctrl.prompt_placeholder)
            entry.set_hexpand(True)
            entry.set_alignment(0.5)
            entry.connect("activate", self._on_prompt_activate)
            self.entry = entry
            bar.append(entry)

            mic_btn = Gtk.Button(label="Mic")
            mic_btn.add_css_class("sios-pill-btn")
            mic_btn.connect("clicked", lambda _b: self._toggle_voice_input())
            bar.append(mic_btn)
            center.append(bar)

            reply = Gtk.Label(label="")
            reply.add_css_class("sios-reply-box")
            reply.set_wrap(True)
            reply.set_max_width_chars(68)
            reply.set_visible(False)
            self.reply_lbl = reply
            center.append(reply)

            root.append(center)

            # Subtle bottom corner controls
            footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            footer.set_halign(Gtk.Align.END)
            footer.set_margin_end(28)
            footer.set_margin_bottom(22)

            manual_btn = Gtk.Button(label="Manual mode")
            manual_btn.add_css_class("sios-subtle-pill")
            manual_btn.connect("clicked", lambda _b: self._open_manual())
            footer.append(manual_btn)

            cfg_btn = Gtk.Button(label="Settings")
            cfg_btn.add_css_class("sios-subtle-pill")
            cfg_btn.set_valign(Gtk.Align.CENTER)
            cfg_btn.connect("clicked", lambda _b: self._toggle_settings())
            footer.append(cfg_btn)

            root.append(footer)
            return root

        def _build_working_screen(self) -> Gtk.Widget:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=26)
            box.set_valign(Gtk.Align.CENTER)
            box.set_halign(Gtk.Align.CENTER)

            box.append(self._make_lightform_area("working", 760, 640, state_override="working"))

            lbl = Gtk.Label(label="Setting up Cyberpunk 2077...")
            lbl.add_css_class("sios-status-pill")
            self.working_lbl = lbl
            box.append(lbl)

            cancel_btn = Gtk.Button(label="Back")
            cancel_btn.add_css_class("sios-subtle-pill")
            cancel_btn.set_halign(Gtk.Align.CENTER)
            cancel_btn.connect("clicked", lambda _b: self._go_home())
            box.append(cancel_btn)
            return box

        def _build_ready_screen(self) -> Gtk.Widget:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
            box.set_valign(Gtk.Align.CENTER)
            box.set_halign(Gtk.Align.CENTER)

            box.append(self._make_lightform_area("ready", 740, 590, state_override="ready"))

            title = Gtk.Label(label=ctrl.ready_title)
            title.add_css_class("sios-ready-title")
            self.ready_lbl = title
            box.append(title)

            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
            row.set_halign(Gtk.Align.CENTER)

            play_btn = Gtk.Button(label=ctrl.ready_primary_label)
            play_btn.add_css_class("sios-btn-primary")
            play_btn.connect("clicked", lambda _b: self._go_home())
            row.append(play_btn)

            later_btn = Gtk.Button(label=ctrl.ready_secondary_label)
            later_btn.add_css_class("sios-btn-secondary")
            later_btn.connect("clicked", lambda _b: self._go_home())
            row.append(later_btn)

            box.append(row)
            return box

        def _build_manual_screen(self) -> Gtk.Widget:
            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

            # Top bar with mini pebble in top-right corner (click to return to SiOS bar)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            top.set_margin_top(18)
            top.set_margin_start(28)
            top.set_margin_end(28)

            term_btn = Gtk.Button(label="Terminal")
            term_btn.add_css_class("sios-subtle-pill")
            term_btn.set_valign(Gtk.Align.CENTER)
            term_btn.connect("clicked", lambda _b: self._launch_terminal())
            top.append(term_btn)

            cfg_btn = Gtk.Button(label="Settings")
            cfg_btn.add_css_class("sios-subtle-pill")
            cfg_btn.set_valign(Gtk.Align.CENTER)
            cfg_btn.connect("clicked", lambda _b: self._toggle_settings())
            top.append(cfg_btn)

            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            top.append(spacer)

            mini_btn = Gtk.Button()
            mini_btn.set_has_frame(False)
            mini_btn.set_tooltip_text("Return to SiOS")
            mini_btn.set_child(self._make_lightform_area("mini", 170, 130, state_override="mini"))
            mini_btn.connect("clicked", lambda _b: self._go_home())
            top.append(mini_btn)

            root.append(top)

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
            body.set_vexpand(True)
            body.set_valign(Gtk.Align.CENTER)
            body.set_halign(Gtk.Align.CENTER)
            self.manual_body = body
            self._populate_manual_folders()
            root.append(body)

            return root

        def _clear_box(self, box: Gtk.Box) -> None:
            child = box.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                box.remove(child)
                child = nxt

        def _populate_manual_folders(self) -> None:
            if self.manual_body is None:
                return
            self._clear_box(self.manual_body)
            grid = Gtk.Grid()
            grid.set_row_spacing(26)
            grid.set_column_spacing(26)
            grid.set_halign(Gtk.Align.CENTER)

            labels = list(FOLDER_ICONS.keys())
            for idx, label in enumerate(labels):
                btn = Gtk.Button()
                btn.add_css_class("sios-tile")
                inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
                inner.set_halign(Gtk.Align.CENTER)
                inner.set_valign(Gtk.Align.CENTER)
                inner.append(self._make_svg_picture(folder_icon_path(label), 64))
                lbl = Gtk.Label(label=label)
                lbl.add_css_class("sios-tile-label")
                inner.append(lbl)
                btn.set_child(inner)
                btn.connect("clicked", lambda _b, name=label: self._open_folder(name))
                grid.attach(btn, idx % 3, idx // 3, 1, 1)

            self.manual_body.append(grid)

        def _open_folder(self, label: str) -> None:
            if self.manual_body is None:
                return
            ctrl.active_folder = label
            self._clear_box(self.manual_body)

            hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
            hdr.set_halign(Gtk.Align.CENTER)
            back_btn = Gtk.Button(label="<- Folders")
            back_btn.add_css_class("sios-subtle-pill")
            back_btn.connect("clicked", lambda _b: self._populate_manual_folders())
            hdr.append(back_btn)
            title = Gtk.Label(label=label)
            title.add_css_class("sios-ready-title")
            hdr.append(title)
            self.manual_body.append(hdr)

            folder_dir = _resolve_folder_dir(label)
            items: list[Path] = []
            if folder_dir.is_dir():
                items = sorted([p for p in folder_dir.iterdir() if not p.name.startswith(".")])[:6]

            grid = Gtk.Grid()
            grid.set_row_spacing(20)
            grid.set_column_spacing(20)
            grid.set_halign(Gtk.Align.CENTER)

            if not items:
                empty = Gtk.Label(label=f"{label} is empty — ask SiOS to create or fetch files here.")
                empty.add_css_class("sios-reply-box")
                self.manual_body.append(empty)
                return

            for idx, item in enumerate(items):
                btn = Gtk.Button()
                btn.add_css_class("sios-tile")
                inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
                inner.set_halign(Gtk.Align.CENTER)
                inner.set_valign(Gtk.Align.CENTER)
                inner.append(self._make_svg_picture(file_icon_path(item), 58))
                lbl = Gtk.Label(label=item.name[:18])
                lbl.add_css_class("sios-tile-label")
                inner.append(lbl)
                btn.set_child(inner)
                btn.connect("clicked", lambda _b, p=item: self._open_file_in_manual(p))
                grid.attach(btn, idx % 3, idx // 3, 1, 1)

            self.manual_body.append(grid)

        def _open_file_in_manual(self, path: Path) -> None:
            def _worker() -> None:
                from sios.opener.resolve import open_anything
                res = open_anything(str(path))
                if not res.ok:
                    dec = detector.observe(
                        StruggleEvent("app_launch_failed", str(path), detail=res.reply, exit_code=1)
                    )
                    if dec.should_offer and dec.offer:
                        GLib.idle_add(self._show_helper_offer, dec.offer)
            threading.Thread(target=_worker, daemon=True).start()

        def _build_settings_drawer(self) -> Gtk.Box:
            nonlocal voice_cfg, helper_cfg
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class("sios-helper-card")

            hdr = Gtk.Label(label="SiOS Settings")
            hdr.add_css_class("sios-helper-title")
            hdr.set_halign(Gtk.Align.START)
            card.append(hdr)

            # Voice gender toggle
            row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row1.append(Gtk.Label(label="Voice:"))
            male_b = Gtk.Button(label="Male (M5)")
            male_b.add_css_class("sios-pill-btn")
            female_b = Gtk.Button(label="Female (F3/F5)")
            female_b.add_css_class("sios-pill-btn")

            def _set_gender(g: str) -> None:
                nonlocal voice_cfg
                voice_cfg.gender = g
                voice_cfg = save_voice_settings(voice_cfg)

            male_b.connect("clicked", lambda _b: _set_gender("male"))
            female_b.connect("clicked", lambda _b: _set_gender("female"))
            row1.append(male_b)
            row1.append(female_b)
            card.append(row1)

            # Voice on/off + Helper on/off
            row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            v_btn = Gtk.Button(label=f"Voice: {'On' if voice_cfg.enabled else 'Off'}")
            v_btn.add_css_class("sios-pill-btn")

            def _toggle_voice(_b: Gtk.Button) -> None:
                nonlocal voice_cfg
                voice_cfg.enabled = not voice_cfg.enabled
                voice_cfg = save_voice_settings(voice_cfg)
                v_btn.set_label(f"Voice: {'On' if voice_cfg.enabled else 'Off'}")

            v_btn.connect("clicked", _toggle_voice)
            row2.append(v_btn)

            h_btn = Gtk.Button(label=f"Helper: {'On' if helper_cfg.enabled else 'Off'}")
            h_btn.add_css_class("sios-pill-btn")

            def _toggle_helper(_b: Gtk.Button) -> None:
                nonlocal helper_cfg
                helper_cfg.enabled = not helper_cfg.enabled
                detector.set_enabled(helper_cfg.enabled)
                save_helper_settings(helper_cfg)
                h_btn.set_label(f"Helper: {'On' if helper_cfg.enabled else 'Off'}")

            h_btn.connect("clicked", _toggle_helper)
            row2.append(h_btn)
            card.append(row2)

            return card

        def _toggle_settings(self) -> None:
            if self.settings_box is not None:
                self.settings_box.set_visible(not self.settings_box.get_visible())

        def _launch_terminal(self) -> None:
            for term in ("foot", "x-terminal-emulator", "xterm"):
                if shutil.which(term):
                    subprocess.Popen([term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return

        def _go_home(self) -> None:
            ctrl.go_home()
            self._sync_ui()

        def _open_manual(self) -> None:
            ctrl.enter_manual()
            self._populate_manual_folders()
            self._sync_ui()

        def _on_prompt_activate(self, entry: Gtk.Entry) -> None:
            text = entry.get_text().strip()
            if not text:
                return
            entry.set_text("")
            intent = ctrl.submit_prompt(text)
            if intent == "manual":
                self._populate_manual_folders()
                self._sync_ui()
                return
            self._sync_ui()
            threading.Thread(target=self._run_agent_prompt, args=(text,), daemon=True).start()

        def _run_agent_prompt(self, text: str) -> None:
            try:
                from sios.agent import Agent
                agent = Agent()
                reply = agent.handle(text)
            except Exception as exc:
                reply = f"I ran into a hiccup: {exc}"

            def _done() -> bool:
                ctrl.go_home()
                ctrl.reply_text = str(reply)
                if self.reply_lbl is not None:
                    self.reply_lbl.set_label(ctrl.reply_text[:320])
                    self.reply_lbl.set_visible(True)
                self._sync_ui()
                if voice_cfg.enabled:
                    threading.Thread(
                        target=lambda: VoiceSynthesizer(voice_cfg, comfort_mode=comfort_mode).speak(ctrl.reply_text[:240]),
                        daemon=True,
                    ).start()
                return False

            GLib.idle_add(_done)

        def _toggle_voice_input(self) -> None:
            if recorder.recording:
                wav = recorder.stop()
                ctrl.stop_listening()
                self._sync_ui()
                if wav:
                    def _stt() -> None:
                        res = transcribe_wav(wav, settings=voice_cfg, comfort_mode=comfort_mode)
                        if res.ok and res.text:
                            GLib.idle_add(self._submit_voice_text, res.text)
                    threading.Thread(target=_stt, daemon=True).start()
            else:
                if recorder.start() is not None:
                    ctrl.start_listening()
                    self._sync_ui()

        def _submit_voice_text(self, text: str) -> bool:
            if self.entry is not None:
                self.entry.set_text(text)
                self._on_prompt_activate(self.entry)
            return False

        def _show_helper_offer(self, offer: Any) -> bool:
            ctrl.show_helper_offer(offer)
            self._render_helper_overlay()
            return False

        def _render_helper_overlay(self) -> None:
            if self.helper_box is None:
                return
            self._clear_box(self.helper_box)
            if ctrl.helper_state == HelperUIState.HIDDEN or ctrl.helper_offer is None:
                self.helper_box.set_visible(False)
                return

            self.helper_box.set_visible(True)
            if ctrl.helper_state == HelperUIState.PILL:
                pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
                pill.add_css_class("sios-helper-pill")
                lbl = Gtk.Label(label=ctrl.helper_offer.pill_text)
                lbl.add_css_class("sios-helper-title")
                pill.append(lbl)

                yes_b = Gtk.Button(label="Yes")
                yes_b.add_css_class("sios-pill-btn")
                yes_b.connect("clicked", lambda _b: self._on_helper_yes())
                pill.append(yes_b)

                no_b = Gtk.Button(label="No thanks")
                no_b.add_css_class("sios-pill-btn")
                no_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=False))
                pill.append(no_b)
                self.helper_box.append(pill)
            elif ctrl.helper_state == HelperUIState.PLAN and ctrl.helper_plan is not None:
                card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
                card.add_css_class("sios-helper-card")
                q = Gtk.Label(label=ctrl.helper_plan.intent_question)
                q.add_css_class("sios-helper-title")
                q.set_halign(Gtk.Align.START)
                q.set_wrap(True)
                card.append(q)

                for i, step in enumerate(ctrl.helper_plan.steps, 1):
                    sl = Gtk.Label(label=f"{i}. {step}")
                    sl.set_halign(Gtk.Align.START)
                    sl.set_wrap(True)
                    card.append(sl)

                btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                btns.set_halign(Gtk.Align.END)
                do_b = Gtk.Button(label="Yes, do it")
                do_b.add_css_class("sios-pill-btn-accent")
                do_b.connect("clicked", lambda _b: self._on_helper_execute())
                btns.append(do_b)

                mute_b = Gtk.Button(label="Don't ask for this")
                mute_b.add_css_class("sios-pill-btn")
                mute_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=True))
                btns.append(mute_b)

                cancel_b = Gtk.Button(label="Cancel")
                cancel_b.add_css_class("sios-pill-btn")
                cancel_b.connect("clicked", lambda _b: self._on_helper_no(mute_task=False))
                btns.append(cancel_b)
                card.append(btns)
                self.helper_box.append(card)

        def _on_helper_yes(self) -> None:
            if ctrl.helper_offer:
                detector.record_yes(ctrl.helper_offer)
                ctrl.accept_helper_pill()
                self._render_helper_overlay()

        def _on_helper_no(self, *, mute_task: bool = False) -> None:
            if ctrl.helper_offer:
                detector.record_no_thanks(ctrl.helper_offer, mute_task=mute_task)
                if mute_task:
                    save_helper_settings(detector.settings)
            ctrl.dismiss_helper()
            self._render_helper_overlay()

        def _on_helper_execute(self) -> None:
            plan = ctrl.helper_plan
            ctrl.dismiss_helper()
            self._render_helper_overlay()
            if plan is None:
                return
            ctrl.start_working(f"Fixing {Path(plan.target).name}...", progress=0.4)
            self._sync_ui()

            def _run() -> None:
                res = execute_plan(plan)
                def _after() -> bool:
                    ctrl.go_home()
                    if self.reply_lbl is not None:
                        self.reply_lbl.set_label(res.summary)
                        self.reply_lbl.set_visible(True)
                    self._sync_ui()
                    return False
                GLib.idle_add(_after)

            threading.Thread(target=_run, daemon=True).start()

        def _sync_ui(self) -> None:
            if self.stack is None:
                return
            page = "home" if ctrl.screen in (UIScreen.HOME, UIScreen.LISTENING) else ctrl.screen.value
            self.stack.set_visible_child_name(page)
            if self.working_lbl is not None and ctrl.status_text:
                self.working_lbl.set_label(ctrl.status_text)
            if self.ready_lbl is not None:
                self.ready_lbl.set_label(ctrl.ready_title)
            self._render_helper_overlay()
            for da in self.draw_areas.values():
                da.queue_draw()

        def _apply_demo_screen(self, name: str) -> None:
            token = name.strip().lower()
            if token == "home":
                ctrl.dismiss_helper()
                ctrl.go_home()
            elif token == "working":
                ctrl.dismiss_helper()
                ctrl.start_working("Setting up Cyberpunk 2077...", progress=0.58)
            elif token == "ready":
                ctrl.dismiss_helper()
                ctrl.finish_ready("Everything is ready. You wanna play now?", "Play now", "Later")
            elif token == "manual":
                ctrl.dismiss_helper()
                ctrl.enter_manual()
                self._populate_manual_folders()
            elif token == "helper":
                ctrl.enter_manual()
                self._populate_manual_folders()
                dec = detector.observe(
                    StruggleEvent("app_launch_failed", "/home/sios/Downloads/PhotoshopSetup.exe", "exit 127", 127)
                )
                if dec.offer:
                    ctrl.show_helper_offer(dec.offer)
            elif token == "helper-plan":
                ctrl.enter_manual()
                self._populate_manual_folders()
                dec = detector.observe(
                    StruggleEvent("app_launch_failed", "/home/sios/Downloads/PhotoshopSetup.exe", "exit 127", 127)
                )
                if dec.offer:
                    ctrl.show_helper_offer(dec.offer)
                    ctrl.accept_helper_pill()
            self._sync_ui()
            try:
                Path("/tmp/sios-ui-screen-done").write_text(token + "\n", encoding="utf-8")
            except OSError:
                pass

        def _poll_state_file(self) -> bool:
            if state_watch_path and state_watch_path.is_file():
                try:
                    raw = state_watch_path.read_text(encoding="utf-8").strip()
                    if raw and raw != self._last_state_token:
                        self._last_state_token = raw
                        self._apply_demo_screen(raw)
                except OSError:
                    pass
            return True

        def _tick_animation(self) -> bool:
            self.phase += 0.08
            for da in self.draw_areas.values():
                if da.get_mapped():
                    da.queue_draw()
            return True

        def _update_clock(self) -> bool:
            if self.clock_lbl is not None:
                self.clock_lbl.set_label(datetime.now().strftime("%H:%M"))
            return True

    app = BreathApp()
    return int(app.run([]))
