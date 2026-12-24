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
    ListeningState,
    pick_best_input_device,
    transcribe_pcm,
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
    recorder = PushToTalkRecorder(preferred_mic=voice_cfg.preferred_mic, store_audio_opt_in=voice_cfg.store_audio_opt_in)
    active_synth = VoiceSynthesizer(voice_cfg, comfort_mode=comfort_mode)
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
            self.goal_box: Gtk.Box | None = None
            self.ready_primary_btn: Gtk.Button | None = None
            self.ready_secondary_btn: Gtk.Button | None = None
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
            stack.add_named(self._build_first_boot_screen(), "first_boot")

            # Floating non-modal "Need a hand?" container at bottom center
            self.helper_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.helper_box.set_halign(Gtk.Align.CENTER)
            self.helper_box.set_valign(Gtk.Align.END)
            self.helper_box.set_margin_bottom(26)
            self.helper_box.set_visible(False)
            overlay.add_overlay(self.helper_box)

            # Floating centered Goal Engine card (preference question or step plan)
            self.goal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            self.goal_box.set_halign(Gtk.Align.CENTER)
            self.goal_box.set_valign(Gtk.Align.END)
            self.goal_box.set_margin_bottom(38)
            self.goal_box.set_visible(False)
            overlay.add_overlay(self.goal_box)

            # Floating settings drawer (top-left/bottom-right)
            self.settings_box = self._build_settings_drawer()
            self.settings_box.set_halign(Gtk.Align.END)
            self.settings_box.set_valign(Gtk.Align.END)
            self.settings_box.set_margin_end(28)
            self.settings_box.set_margin_bottom(78)
            self.settings_box.set_visible(False)
            overlay.add_overlay(self.settings_box)

            # Apply initial demo screen if requested, or auto-resume a post-reboot goal
            if demo_screen:
                self._apply_demo_screen(demo_screen)
            else:
                from sios.goals.persistence import load_pending_goal_run

                pending = load_pending_goal_run()
                if pending is not None:
                    ctrl.start_working("Resuming your goal after restart…", progress=0.5)
                    self._sync_ui()

                    def _resume_worker() -> None:
                        from sios.goals.engine import GoalEngine

                        eng = GoalEngine()
                        res = eng.resume_pending(
                            confirm=lambda _p: True,
                            on_progress=lambda i, t, lbl, f: GLib.idle_add(self._update_goal_progress, f, f"{lbl} ({i}/{t})"),
                        )
                        if res is not None:
                            GLib.idle_add(self._finish_goal_ui, res)

                    threading.Thread(target=_resume_worker, daemon=True).start()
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

            # Visible local-only voice listening indicator
            mic_st = pick_best_input_device(voice_cfg.preferred_mic)
            init_vstate = (
                ListeningState.OFF
                if not voice_cfg.enabled
                else (
                    ListeningState.NO_MIC_FALLBACK
                    if not mic_st.available
                    else (ListeningState.WAKE_ARMED if voice_cfg.wake_word_enabled else ListeningState.IDLE_PTT)
                )
            )
            ctrl.set_voice_indicator(
                init_vstate.value,
                init_vstate.indicator_label,
                mic_available=mic_st.available,
                wake_enabled=voice_cfg.wake_word_enabled,
            )
            v_ind = Gtk.Label(label=ctrl.voice_indicator_text)
            v_ind.add_css_class("sios-subtle-pill")
            v_ind.set_halign(Gtk.Align.CENTER)
            self.voice_indicator_lbl = v_ind
            center.append(v_ind)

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
            play_btn.connect("clicked", lambda _b: self._on_ready_primary())
            self.ready_primary_btn = play_btn
            row.append(play_btn)

            later_btn = Gtk.Button(label=ctrl.ready_secondary_label)
            later_btn.add_css_class("sios-btn-secondary")
            later_btn.connect("clicked", lambda _b: self._on_ready_secondary())
            self.ready_secondary_btn = later_btn
            row.append(later_btn)

            box.append(row)
            return box

        def _build_first_boot_screen(self) -> Gtk.Widget:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
            box.set_valign(Gtk.Align.CENTER)
            box.set_halign(Gtk.Align.CENTER)
            box.set_margin_start(48)
            box.set_margin_end(48)

            box.append(self._make_lightform_area("first_boot", 580, 420, state_override="working"))

            title = Gtk.Label(label="Getting to know your PC…")
            title.add_css_class("sios-ready-title")
            title.set_wrap(True)
            title.set_justify(Gtk.Justification.CENTER)
            self.fb_title_lbl = title
            box.append(title)

            sub = Gtk.Label(label="")
            sub.add_css_class("sios-status-pill")
            sub.set_wrap(True)
            sub.set_max_width_chars(68)
            sub.set_justify(Gtk.Justification.CENTER)
            self.fb_sub_lbl = sub
            box.append(sub)

            btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            btn_row.set_halign(Gtk.Align.CENTER)
            self.fb_btn_row = btn_row
            box.append(btn_row)
            return box

        def _render_first_boot(self) -> None:
            flow = ctrl.first_boot_flow
            if flow is None or not hasattr(self, "fb_btn_row"):
                return
            from sios.first_boot import ANTS_HONEST_SUMMARY, FirstBootStep, SUPPORTED_LANGUAGES, VOICE_OPTIONS

            while True:
                child = self.fb_btn_row.get_first_child()
                if child is None:
                    break
                self.fb_btn_row.remove(child)

            def _add_btn(label: str, cb: Any, primary: bool = False) -> None:
                b = Gtk.Button(label=label)
                b.add_css_class("sios-btn-primary" if primary else "sios-btn-secondary")
                b.connect("clicked", lambda _w: cb())
                self.fb_btn_row.append(b)

            step = flow.step
            if step == FirstBootStep.SCAN:
                self.fb_title_lbl.set_label(flow.current_beat)
                summary = flow.scan.friendly_summary if flow.scan else "Checking CPU, memory, graphics, sound, and mic…"
                self.fb_sub_lbl.set_label(summary)
                self.fb_sub_lbl.set_visible(True)
                def _continue_scan() -> None:
                    flow.finish_scan()
                    self._sync_ui()
                _add_btn("Continue", _continue_scan, primary=True)
            elif step == FirstBootStep.LANGUAGE:
                self.fb_title_lbl.set_label("Which language do you prefer?")
                self.fb_sub_lbl.set_label("Used for chat and local voice recognition. You can change it anytime.")
                self.fb_sub_lbl.set_visible(True)
                for code, name in SUPPORTED_LANGUAGES:
                    _add_btn(name, lambda c=code: (flow.choose_language(c), self._sync_ui()), primary=(code == "en"))
            elif step == FirstBootStep.VOICE:
                self.fb_title_lbl.set_label("Pick a voice for SiOS")
                self.fb_sub_lbl.set_label("100% offline on your PC. Male voice 2 or Female voice 3, or keep it quiet.")
                self.fb_sub_lbl.set_visible(True)
                for opt in VOICE_OPTIONS:
                    vid = opt["id"]
                    _add_btn(opt["label"], lambda v=vid: (flow.choose_voice(v), self._sync_ui()), primary=(vid == "male"))
            elif step == FirstBootStep.MODE:
                self.fb_title_lbl.set_label("How should SiOS improve itself?")
                self.fb_sub_lbl.set_label("Local mode improves only when needed or asked. Connected mode can also pull vetted updates from GitHub.")
                self.fb_sub_lbl.set_visible(True)
                _add_btn("Local mode (recommended)", lambda: (flow.choose_mode("local"), self._sync_ui()), primary=True)
                _add_btn("Connected mode", lambda: (flow.choose_mode("connected"), self._sync_ui()), primary=False)
            elif step == FirstBootStep.ANTS:
                self.fb_title_lbl.set_label("Join the optional Ants network?")
                self.fb_sub_lbl.set_label(ANTS_HONEST_SUMMARY)
                self.fb_sub_lbl.set_visible(True)
                _add_btn("Keep off (default)", lambda: self._fb_after_ants(False), primary=True)
                _add_btn("Join Ants", lambda: self._fb_after_ants(True), primary=False)
            elif step == FirstBootStep.IMPORT:
                self.fb_title_lbl.set_label(flow.import_offer.question or "Bring over files from your old OS?")
                self.fb_sub_lbl.set_label("Copy only — your old OS and files are never modified. Offered once; always optional.")
                self.fb_sub_lbl.set_visible(True)
                _add_btn("Yes, bring my files", lambda: self._fb_finish("yes"), primary=True)
                _add_btn("Not now", lambda: self._fb_finish("not_now"), primary=False)
                _add_btn("Never", lambda: self._fb_finish("never"), primary=False)
            else:
                self._fb_finish()

        def _fb_after_ants(self, opt_in: bool) -> None:
            flow = ctrl.first_boot_flow
            if flow is None:
                return
            from sios.first_boot import FirstBootStep
            nxt = flow.choose_ants(opt_in)
            if nxt == FirstBootStep.READY:
                self._fb_finish()
            else:
                self._sync_ui()

        def _fb_finish(self, import_choice: str | None = None) -> None:
            flow = ctrl.first_boot_flow
            if flow is not None:
                if import_choice is not None:
                    flow.choose_import(import_choice)
                flow.apply()
            ctrl.finish_first_boot()
            self._sync_ui()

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

            # Opt-in local wake word (OFF by default) + privacy notice
            w_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            w_btn = Gtk.Button(label=f'Wake word ("Hey SiOS"): {"On (local)" if voice_cfg.wake_word_enabled else "Off"}')
            w_btn.add_css_class("sios-pill-btn")

            def _toggle_wake(_b: Gtk.Button) -> None:
                nonlocal voice_cfg
                voice_cfg.wake_word_enabled = not voice_cfg.wake_word_enabled
                voice_cfg = save_voice_settings(voice_cfg)
                w_btn.set_label(f'Wake word ("Hey SiOS"): {"On (local)" if voice_cfg.wake_word_enabled else "Off"}')
                self._update_voice_indicator(
                    ListeningState.WAKE_ARMED if voice_cfg.wake_word_enabled else ListeningState.IDLE_PTT
                )

            w_btn.connect("clicked", _toggle_wake)
            w_row.append(w_btn)
            w_priv = Gtk.Label(label="100% local · 0 bytes sent · audio never saved")
            w_row.append(w_priv)
            card.append(w_row)

            # Saved Goal Engine preferences (user can change anytime)
            from sios.goals.preferences import PREFERENCE_OPTIONS, get_preference, set_preference

            for pref_key, pref_opts in PREFERENCE_OPTIONS.items():
                prow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                cur_val = get_preference(pref_key) or pref_opts[0]
                plbl = Gtk.Label(label=f"{pref_key.replace('_', ' ').title()}:")
                prow.append(plbl)
                pbtn = Gtk.Button(label=cur_val)
                pbtn.add_css_class("sios-pill-btn")

                def _cycle_pref(_b: Gtk.Button, k: str = pref_key, opts: list[str] = pref_opts, btn: Gtk.Button = pbtn) -> None:
                    cur = get_preference(k) or opts[0]
                    nxt = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0]
                    set_preference(k, nxt)
                    btn.set_label(nxt)

                pbtn.connect("clicked", _cycle_pref)
                prow.append(pbtn)
                card.append(prow)
            card.append(row2)

            # Local AI Brain (Model Scout: active model, pin toggle, rollback)
            try:
                from sios.brain.manager import brain_status, pin_model, rollback_model, unpin_model

                bst = brain_status()
                brow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                blbl = Gtk.Label(label=f"Brain: {bst['active_model']}")
                brow.append(blbl)
                pin_btn = Gtk.Button(label="Unpin" if bst.get("pinned_model") else "Pin")
                pin_btn.add_css_class("sios-pill-btn")

                def _toggle_pin(_b: Gtk.Button) -> None:
                    cur = brain_status()
                    if cur.get("pinned_model"):
                        unpin_model()
                        pin_btn.set_label("Pin")
                    else:
                        pin_model(cur["active_model"])
                        pin_btn.set_label("Unpin")

                pin_btn.connect("clicked", _toggle_pin)
                brow.append(pin_btn)
                if bst.get("previous_model"):
                    rb_btn = Gtk.Button(label="Rollback brain")
                    rb_btn.add_css_class("sios-pill-btn")

                    def _do_rb(_b: Gtk.Button) -> None:
                        res = rollback_model()
                        blbl.set_label(f"Brain: {res.get('active_model', bst['active_model'])}")

                    rb_btn.connect("clicked", _do_rb)
                    brow.append(rb_btn)
                card.append(brow)
            except Exception:
                pass

            # Ants P2P network toggle (Off / Receive / Full) + 'What Ants sent' privacy ledger
            try:
                from sios.ants.ledger import PrivacyLedger
                from sios.ants import settings as ants_settings

                arow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                cur_lvl = ants_settings.get_level()
                ants_btn = Gtk.Button(label=f"Ants: {cur_lvl.title()}")
                ants_btn.add_css_class("sios-pill-btn")

                def _cycle_ants(_b: Gtk.Button) -> None:
                    order = ["off", "receive", "full"]
                    cur = ants_settings.get_level()
                    nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "off"
                    ants_settings.set_level(nxt, confirm=True)
                    ants_btn.set_label(f"Ants: {nxt.title()}")

                ants_btn.connect("clicked", _cycle_ants)
                arow.append(ants_btn)

                sent_btn = Gtk.Button(label="What Ants sent")
                sent_btn.add_css_class("sios-pill-btn")

                def _show_ants_sent(_b: Gtk.Button) -> None:
                    report = PrivacyLedger().format_human(limit=15)
                    ctrl.reply_text = report
                    self._sync_ui()

                sent_btn.connect("clicked", _show_ants_sent)
                arow.append(sent_btn)
                card.append(arow)
            except Exception:
                pass

            # Self-Improvement Loop controls (Pause/Resume, Ask first, Journal, Undo last)
            try:
                from sios.self_improve.apply import rollback_last_improvement
                from sios.self_improve.journal import (
                    format_improvement_journal,
                    load_improve_settings,
                    update_improve_settings,
                )

                si_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                si_cfg = load_improve_settings()
                si_pause_btn = Gtk.Button(label="Improve: Paused" if si_cfg.paused else "Improve: On")
                si_pause_btn.add_css_class("sios-pill-btn")

                def _toggle_si_pause(_b: Gtk.Button) -> None:
                    cur = load_improve_settings()
                    nxt = update_improve_settings(paused=not cur.paused)
                    si_pause_btn.set_label("Improve: Paused" if nxt.paused else "Improve: On")

                si_pause_btn.connect("clicked", _toggle_si_pause)
                si_row.append(si_pause_btn)

                si_ask_btn = Gtk.Button(label="Ask first: On" if si_cfg.approval_required else "Ask first: Off")
                si_ask_btn.add_css_class("sios-pill-btn")

                def _toggle_si_ask(_b: Gtk.Button) -> None:
                    cur = load_improve_settings()
                    nxt = update_improve_settings(approval_required=not cur.approval_required)
                    si_ask_btn.set_label("Ask first: On" if nxt.approval_required else "Ask first: Off")

                si_ask_btn.connect("clicked", _toggle_si_ask)
                si_row.append(si_ask_btn)

                si_log_btn = Gtk.Button(label="What SiOS improved")
                si_log_btn.add_css_class("sios-pill-btn")

                def _show_si_journal(_b: Gtk.Button) -> None:
                    ctrl.reply_text = format_improvement_journal(limit=10)
                    self._sync_ui()

                si_log_btn.connect("clicked", _show_si_journal)
                si_row.append(si_log_btn)

                si_undo_btn = Gtk.Button(label="Undo last")
                si_undo_btn.add_css_class("sios-pill-btn")

                def _undo_si_last(_b: Gtk.Button) -> None:
                    _ok, msg = rollback_last_improvement()
                    ctrl.reply_text = msg
                    self._sync_ui()

                si_undo_btn.connect("clicked", _undo_si_last)
                si_row.append(si_undo_btn)
                card.append(si_row)
            except Exception:
                pass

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
            from sios.goals.intents import parse_goal_intent
            from sios.goals.engine import GoalEngine

            low = text.lower()
            if any(trig in low for trig in ("i wanna use the pc manually", "use the pc manually", "manual mode", "open desktop", "show files", "my files")):
                ctrl.clear_goal_overlays()
                ctrl.enter_manual()
                self._populate_manual_folders()
                self._sync_ui()
                return

            goal_intent = parse_goal_intent(text)
            if goal_intent is not None:
                engine = GoalEngine()
                plan = engine.resolve(goal_intent)
                if plan.pending_question is not None:
                    ctrl.show_goal_question(plan.pending_question, prompt=text)
                else:
                    ctrl.show_goal_plan(plan, prompt=text)
                self._sync_ui()
                return

            intent = ctrl.submit_prompt(text)
            if intent == "manual":
                self._populate_manual_folders()
                self._sync_ui()
                return
            self._sync_ui()
            threading.Thread(target=self._run_agent_prompt, args=(text,), daemon=True).start()

        def _on_ready_primary(self) -> None:
            if ctrl.goal_result is not None:
                from sios.goals.engine import GoalEngine

                res = ctrl.goal_result
                ctrl.mark_goal_active(res.goal_id)
                GoalEngine().launch_ready(res)
                ctrl.goal_result = None
            ctrl.go_home()
            self._sync_ui()

        def _on_ready_secondary(self) -> None:
            if ctrl.goal_result is not None:
                ctrl.defer_current_goal()
            else:
                ctrl.go_home()
            self._sync_ui()

        def _on_goal_answer(self, key: str, value: str) -> None:
            from sios.goals.engine import GoalEngine

            engine = GoalEngine()
            plan = engine.resolve(ctrl.goal_prompt, answers={key: value})
            if plan.pending_question is not None:
                ctrl.show_goal_question(plan.pending_question, prompt=ctrl.goal_prompt)
            else:
                ctrl.show_goal_plan(plan, prompt=ctrl.goal_prompt)
            self._sync_ui()

        def _on_goal_execute(self) -> None:
            plan = ctrl.goal_plan
            ctrl.clear_goal_overlays()
            if plan is None:
                self._sync_ui()
                return
            first_lbl = plan.steps[0].working_text if plan.steps else f"Working on {plan.intent.target}…"
            ctrl.start_working(first_lbl, progress=0.15)
            self._sync_ui()

            def _worker() -> None:
                from sios.goals.engine import GoalEngine

                engine = GoalEngine()

                def _prog(idx: int, total: int, label: str, frac: float) -> None:
                    GLib.idle_add(self._update_goal_progress, frac, f"{label} ({idx}/{total})")

                res = engine.execute(plan, confirm=lambda _p: True, on_progress=_prog)
                GLib.idle_add(self._finish_goal_ui, res)

            threading.Thread(target=_worker, daemon=True).start()

        def _update_goal_progress(self, frac: float, label: str) -> bool:
            ctrl.update_progress(frac, label)
            self._sync_ui()
            return False

        def _finish_goal_ui(self, res: Any) -> bool:
            ctrl.finish_goal_ready(res)
            self._sync_ui()
            return False

        def _render_goal_overlay(self) -> None:
            if self.goal_box is None:
                return
            self._clear_box(self.goal_box)
            if ctrl.goal_question is None and ctrl.goal_plan is None:
                self.goal_box.set_visible(False)
                return

            self.goal_box.set_visible(True)
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            card.add_css_class("sios-helper-card")

            if ctrl.goal_question is not None:
                q = ctrl.goal_question
                if ctrl.goal_prompt:
                    sub = Gtk.Label(label=f'“{ctrl.goal_prompt}”')
                    sub.set_halign(Gtk.Align.START)
                    card.append(sub)
                hdr = Gtk.Label(label=q.question)
                hdr.add_css_class("sios-helper-title")
                hdr.set_halign(Gtk.Align.START)
                card.append(hdr)
                if getattr(q, "reason", ""):
                    rs = Gtk.Label(label=q.reason)
                    rs.set_halign(Gtk.Align.START)
                    rs.set_wrap(True)
                    card.append(rs)

                opts_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
                for idx, opt in enumerate(q.options):
                    btn = Gtk.Button(label=opt)
                    btn.add_css_class("sios-pill-btn-accent" if idx == 0 else "sios-pill-btn")
                    btn.connect("clicked", lambda _b, k=q.key, v=opt: self._on_goal_answer(k, v))
                    opts_row.append(btn)
                card.append(opts_row)
                self.goal_box.append(card)
                return

            plan = ctrl.goal_plan
            title_txt = f"Plan for “{plan.intent.raw_text}”"
            hdr = Gtk.Label(label=title_txt)
            hdr.add_css_class("sios-helper-title")
            hdr.set_halign(Gtk.Align.START)
            hdr.set_wrap(True)
            card.append(hdr)

            for i, step in enumerate(plan.steps, 1):
                tag = "  [needs confirmation]" if step.requires_confirmation else ""
                sl = Gtk.Label(label=f"{i}. {step.title}{tag}")
                sl.set_halign(Gtk.Align.START)
                sl.set_wrap(True)
                card.append(sl)

            fit = (plan.advisories or {}).get("hardware_fit")
            if isinstance(fit, dict) and fit.get("message"):
                fl = Gtk.Label(label=f"Hardware: {fit['message']}")
                fl.set_halign(Gtk.Align.START)
                fl.set_wrap(True)
                card.append(fl)

            for w in (plan.warnings or []):
                wl = Gtk.Label(label=f"Note: {w}")
                wl.set_halign(Gtk.Align.START)
                wl.set_wrap(True)
                card.append(wl)

            btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            btns.set_halign(Gtk.Align.END)
            go_b = Gtk.Button(label="Go ahead")
            go_b.add_css_class("sios-pill-btn-accent")
            go_b.connect("clicked", lambda _b: self._on_goal_execute())
            btns.append(go_b)

            cancel_b = Gtk.Button(label="Cancel")
            cancel_b.add_css_class("sios-pill-btn")
            cancel_b.connect("clicked", lambda _b: (ctrl.clear_goal_overlays(), self._sync_ui()))
            btns.append(cancel_b)
            card.append(btns)
            self.goal_box.append(card)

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
                        target=lambda: active_synth.speak(ctrl.reply_text[:240]),
                        daemon=True,
                    ).start()
                return False

            GLib.idle_add(_done)

        def _update_voice_indicator(self, vstate: ListeningState) -> None:
            ctrl.set_voice_indicator(vstate.value, vstate.indicator_label, wake_enabled=voice_cfg.wake_word_enabled)
            lbl = getattr(self, "voice_indicator_lbl", None)
            if lbl is not None:
                lbl.set_label(ctrl.voice_indicator_text)

        def _toggle_voice_input(self) -> None:
            # Barge-in: tapping mic/glass bar immediately interrupts active TTS playback
            if voice_cfg.barge_in_enabled and active_synth.is_speaking:
                active_synth.stop_speaking()
            if recorder.recording:
                pcm = recorder.stop_pcm()
                ctrl.stop_listening()
                self._update_voice_indicator(ListeningState.PROCESSING if pcm else ListeningState.IDLE_PTT)
                self._sync_ui()
                if pcm:
                    def _stt() -> None:
                        res = transcribe_pcm(pcm, settings=voice_cfg, comfort_mode=comfort_mode)
                        idle_st = ListeningState.WAKE_ARMED if voice_cfg.wake_word_enabled else ListeningState.IDLE_PTT
                        GLib.idle_add(self._update_voice_indicator, idle_st)
                        if res.ok and res.text:
                            GLib.idle_add(self._submit_voice_text, res.text)
                    threading.Thread(target=_stt, daemon=True).start()
            else:
                if recorder.start():
                    ctrl.start_listening()
                    self._update_voice_indicator(ListeningState.LISTENING)
                    self._sync_ui()
                else:
                    self._update_voice_indicator(ListeningState.NO_MIC_FALLBACK)
                    if self.entry is not None:
                        self.entry.grab_focus()

        def _submit_voice_text(self, text: str) -> bool:
            if ctrl.goal_question is not None:
                matched = ctrl.answer_goal_question_by_voice(text)
                if matched is not None:
                    self._on_goal_answer(matched[0], matched[1])
                    return False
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
            if self.ready_primary_btn is not None:
                self.ready_primary_btn.set_label(ctrl.ready_primary_label)
            if self.ready_secondary_btn is not None:
                self.ready_secondary_btn.set_label(ctrl.ready_secondary_label)
            self._render_helper_overlay()
            self._render_goal_overlay()
            self._render_first_boot()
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
            elif token == "goal-music-question":
                from sios.goals.engine import GoalEngine
                from sios.goals.system import SimulatedGoalSystem, make_profile

                ctrl.dismiss_helper()
                eng = GoalEngine(SimulatedGoalSystem(make_profile("no_browser_muted"), persist=False))
                plan = eng.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music"}, persist_answers=False)
                ctrl.show_goal_question(plan.pending_question, prompt="Play Bohemian Rhapsody")
            elif token == "goal-music-plan":
                from sios.goals.engine import GoalEngine
                from sios.goals.system import SimulatedGoalSystem, make_profile

                ctrl.dismiss_helper()
                eng = GoalEngine(SimulatedGoalSystem(make_profile("no_browser_muted"), persist=False))
                plan = eng.resolve("Play Bohemian Rhapsody", answers={"music_service": "YouTube Music", "browser": "Firefox"}, persist_answers=False)
                ctrl.show_goal_plan(plan, prompt="Play Bohemian Rhapsody")
            elif token == "goal-music-working":
                ctrl.dismiss_helper()
                ctrl.clear_goal_overlays()
                ctrl.start_working("Installing Firefox & unmuting speakers… (2/3)", progress=0.64)
            elif token == "goal-music-done":
                ctrl.dismiss_helper()
                ctrl.clear_goal_overlays()
                ctrl.finish_ready("Bohemian Rhapsody is playing.", "Done", "Later")
            elif token == "goal-game-plan":
                from sios.goals.engine import GoalEngine
                from sios.goals.system import SimulatedGoalSystem, make_profile

                ctrl.dismiss_helper()
                eng = GoalEngine(SimulatedGoalSystem(make_profile("nvidia_gamer"), persist=False))
                plan = eng.resolve("I wanna play Cyberpunk 2077", persist_answers=False)
                ctrl.show_goal_plan(plan, prompt="I wanna play Cyberpunk 2077")
            elif token == "goal-game-working":
                ctrl.dismiss_helper()
                ctrl.clear_goal_overlays()
                ctrl.start_working("Installing Steam & enabling Proton Experimental… (5/7)", progress=0.68)
            elif token == "goal-game-ready":
                ctrl.dismiss_helper()
                ctrl.clear_goal_overlays()
                ctrl.finish_ready("Everything is ready. You wanna play now?", "Play now", "Later")
            elif token.startswith("first-boot-"):
                from sios.first_boot import FirstBootFlow, FirstBootStep

                ctrl.dismiss_helper()
                ctrl.clear_goal_overlays()
                flow = FirstBootFlow(old_os_label="Windows")
                flow.perform_scan(run_autopilot=False)
                if token == "first-boot-scan":
                    flow.step = FirstBootStep.SCAN
                    ctrl.start_first_boot(flow)
                elif token == "first-boot-language":
                    flow.step = FirstBootStep.LANGUAGE
                    ctrl.start_first_boot(flow)
                elif token == "first-boot-voice":
                    flow.step = FirstBootStep.VOICE
                    ctrl.start_first_boot(flow)
                elif token == "first-boot-mode":
                    flow.step = FirstBootStep.MODE
                    ctrl.start_first_boot(flow)
                elif token == "first-boot-ants":
                    flow.step = FirstBootStep.ANTS
                    ctrl.start_first_boot(flow)
                elif token == "first-boot-import":
                    flow.step = FirstBootStep.IMPORT
                    ctrl.start_first_boot(flow)
                else:
                    ctrl.finish_first_boot()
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
