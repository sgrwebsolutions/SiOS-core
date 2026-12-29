"""Compact frosted-glass omnipresent command overlay for Breath GTK4 (Upgrade 90 / ADR 0166).

Opens over any view (Home, Hybrid, Manual, Files, Rewind) via Super+Space,
Ctrl+Space, or the unobtrusive orb button in the Manual bar and Hybrid panel.
Includes text entry, push-to-talk mic button, live multi-step progress,
inline replies, natural Yes/No confirmation buttons, and Undo.
"""

from __future__ import annotations

import ctypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

COMMAND_OVERLAY_CSS = """
.sios-cmd-backdrop {
    background: rgba(15, 23, 42, 0.20);
}
window.sios-floating-overlay-win {
    background: transparent;
    background-color: transparent;
}
.sios-floating-backdrop {
    background: rgba(15, 23, 42, 0.12);
}
.sios-cmd-card {
    background: rgba(255, 255, 255, 0.92);
    border: 1.5px solid rgba(110, 128, 200, 0.30);
    border-radius: 24px;
    padding: 18px 20px;
    box-shadow: 0 22px 60px rgba(15, 23, 42, 0.22);
}
.sios-cmd-title {
    font-size: 16px;
    font-weight: 700;
    color: #1f2438;
}
.sios-cmd-ctx-badge {
    font-size: 12px;
    font-weight: 600;
    color: #495682;
    background: rgba(110, 128, 200, 0.14);
    border-radius: 999px;
    padding: 3px 10px;
}
.sios-cmd-entry {
    font-size: 15px;
    padding: 9px 14px;
    border-radius: 14px;
    background: rgba(244, 246, 255, 0.92);
    border: 1px solid rgba(110, 128, 200, 0.28);
    color: #1c2233;
}
.sios-cmd-reply-scroll {
    background: rgba(244, 246, 255, 0.72);
    border: 1px solid rgba(110, 128, 200, 0.20);
    border-radius: 14px;
    padding: 10px 12px;
}
.sios-cmd-reply-text {
    font-size: 14px;
    color: #20273c;
}
.sios-cmd-progress-box {
    background: rgba(235, 240, 255, 0.76);
    border: 1px solid rgba(110, 128, 200, 0.24);
    border-radius: 12px;
    padding: 8px 12px;
}
.sios-cmd-progress-lbl {
    font-size: 13px;
    font-weight: 600;
    color: #2e3d6b;
}
.sios-cmd-listening-pill {
    font-size: 12px;
    font-weight: 600;
    color: #3b4b7a;
    background: rgba(110, 128, 200, 0.14);
    border-radius: 999px;
    padding: 3px 10px;
}
.sios-cmd-listening-active {
    color: #8f2338;
    background: rgba(255, 118, 136, 0.22);
    border: 1px solid rgba(220, 74, 102, 0.42);
}
.sios-cmd-transcript {
    font-size: 13px;
    font-style: italic;
    color: #324066;
    background: rgba(235, 240, 255, 0.65);
    border-radius: 10px;
    padding: 6px 10px;
}
button.sios-cmd-orb-btn {
    border-radius: 999px;
    padding: 4px 12px;
    font-size: 13px;
    font-weight: 600;
    background: linear-gradient(135deg, rgba(255, 148, 122, 0.26), rgba(128, 148, 255, 0.26));
    border: 1px solid rgba(120, 136, 210, 0.38);
    color: #1f253a;
}
button.sios-cmd-orb-btn:hover {
    background: linear-gradient(135deg, rgba(255, 148, 122, 0.40), rgba(128, 148, 255, 0.40));
}
button.sios-tile-selected {
    border: 2px solid rgba(98, 120, 232, 0.85);
    background: rgba(226, 233, 255, 0.88);
}
"""

COMMAND_OVERLAY_DARK_CSS = """
.sios-cmd-backdrop { background: rgba(6, 10, 20, 0.42); }
.sios-cmd-card { background: rgba(24, 30, 46, 0.96); border-color: rgba(154, 174, 232, 0.34); color: #eef2ff; }
.sios-cmd-title, .sios-cmd-reply-text { color: #eef2ff; }
.sios-cmd-ctx-badge { background: rgba(140, 162, 232, 0.22); color: #d8e2ff; }
.sios-cmd-entry { background: rgba(16, 20, 32, 0.94); color: #eef2ff; border-color: rgba(154, 174, 232, 0.34); }
.sios-cmd-reply-scroll, .sios-cmd-progress-box { background: rgba(18, 24, 38, 0.86); border-color: rgba(154, 174, 232, 0.26); }
.sios-cmd-progress-lbl { color: #d6e0ff; }
.sios-cmd-listening-pill { background: rgba(140, 162, 232, 0.22); color: #dce5ff; }
.sios-cmd-listening-active { background: rgba(232, 86, 114, 0.30); color: #ffd9e0; border-color: rgba(255, 130, 152, 0.50); }
.sios-cmd-transcript { background: rgba(20, 28, 46, 0.88); color: #dbe4ff; }
button.sios-cmd-orb-btn { color: #eef2ff; border-color: rgba(160, 180, 235, 0.45); }
"""

COMMAND_OVERLAY_HC_CSS = """
.sios-cmd-backdrop { background: rgba(0, 0, 0, 0.65); }
.sios-cmd-card, .sios-cmd-entry, .sios-cmd-reply-scroll, .sios-cmd-progress-box {
    background: #000000; color: #ffffff; border: 2px solid #ffffff;
}
.sios-cmd-title, .sios-cmd-reply-text, .sios-cmd-progress-lbl, .sios-cmd-ctx-badge, .sios-cmd-listening-pill, .sios-cmd-transcript { color: #ffffff; }
button.sios-cmd-orb-btn { background: #000000; color: #ffffff; border: 2px solid #ffffff; }
"""


def summon_signal_path() -> Path:
    """Return the user-private summon signal file path for labwc -> BreathApp IPC."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir and os.path.isdir(runtime_dir):
        return Path(runtime_dir) / "sios-summon"
    return Path(f"/tmp/sios-summon-{os.getuid()}")


_VALID_SUMMON_MODES = frozenset({"text", "voice", "htt_press", "htt_release", "htt_cancel"})


def write_summon_signal(*, voice: bool = False, mode: str | None = None) -> Path:
    """Signal a running BreathApp instance to raise its window or trigger hold-to-talk."""
    p = summon_signal_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    if mode is not None and mode in _VALID_SUMMON_MODES:
        eff_mode = mode
    else:
        eff_mode = "voice" if voice else "text"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, f"{time.time():.6f} {eff_mode}\n".encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, p)
    return p


def read_summon_signal_mode(path: Path | None = None) -> tuple[float, str]:
    """Read summon signal mtime and mode ('text'|'voice'|'htt_press'|'htt_release'|'htt_cancel')."""
    p = path or summon_signal_path()
    try:
        if not p.is_file():
            return 0.0, "text"
        mtime = p.stat().st_mtime
        txt = p.read_text(encoding="utf-8", errors="ignore").strip()
        parts = txt.split()
        mode = parts[1] if len(parts) >= 2 and parts[1] in _VALID_SUMMON_MODES else ("voice" if "voice" in parts else "text")
        return mtime, mode
    except OSError:
        return 0.0, "text"


def read_summon_signal(path: Path | None = None) -> tuple[float, bool]:
    """Read summon signal mtime and whether voice listening was requested."""
    mtime, mode = read_summon_signal_mode(path)
    return mtime, (mode == "voice")


def try_preload_gtk4_layer_shell() -> bool:
    """Preload libgtk4-layer-shell.so.0 with RTLD_GLOBAL before GTK imports Wayland."""
    for lib_name in ("libgtk4-layer-shell.so.0", "/usr/lib/x86_64-linux-gnu/libgtk4-layer-shell.so.0"):
        try:
            ctypes.CDLL(lib_name, mode=ctypes.RTLD_GLOBAL)
            return True
        except OSError:
            continue
    return False


def detect_layer_shell() -> Any | None:
    """Return the Gtk4LayerShell GI module if installed and supported on this Wayland compositor."""
    try:
        import gi

        gi.require_version("Gtk4LayerShell", "1.0")
        from gi.repository import Gtk4LayerShell

        if hasattr(Gtk4LayerShell, "is_supported") and not Gtk4LayerShell.is_supported():
            return None
        return Gtk4LayerShell
    except Exception:
        return None


def build_labwc_rc_xml(
    *,
    global_htt_enabled: bool = True,
    global_htt_key: str | None = None,
) -> str:
    """Return a clean minimal labwc rc.xml binding Super+Space and global hold-to-talk.

    Targets only the compact floating 'Ask SiOS' window (never raising the fullscreen Breath shell
    over other apps) and marks it undecorated + always-on-top when layer-shell is unavailable.
    """
    from sios.ui.global_hold_to_talk import GLOBAL_HTT_KEYS, normalize_global_htt_key

    htt_xml = ""
    if global_htt_enabled:
        spec = GLOBAL_HTT_KEYS[normalize_global_htt_key(global_htt_key)]
        htt_xml = (
            f'    <keybind key="{spec.xkb_key}">\n'
            '      <action name="Execute" command="sios ui --htt-press" />\n'
            '      <action name="ForEach">\n'
            '        <query identifier="org.sios.BreathShell" title="Ask SiOS" />\n'
            '        <then>\n'
            '          <action name="Focus" />\n'
            '          <action name="Raise" />\n'
            '        </then>\n'
            '      </action>\n'
            '    </keybind>\n'
            f'    <keybind key="{spec.xkb_key}" onRelease="yes">\n'
            '      <action name="Execute" command="sios ui --htt-release" />\n'
            '    </keybind>\n'
        )
    return (
        '<?xml version="1.0"?>\n'
        '<labwc_config>\n'
        '  <windowRules>\n'
        '    <windowRule identifier="org.sios.BreathShell" title="Ask SiOS" serverDecoration="no">\n'
        '      <action name="ToggleAlwaysOnTop" />\n'
        '    </windowRule>\n'
        '  </windowRules>\n'
        '  <keyboard>\n'
        '    <default />\n'
        '    <keybind key="W-space">\n'
        '      <action name="Execute" command="sios ui --summon" />\n'
        '      <action name="ForEach">\n'
        '        <query identifier="org.sios.BreathShell" title="Ask SiOS" />\n'
        '        <then>\n'
        '          <action name="Focus" />\n'
        '          <action name="Raise" />\n'
        '        </then>\n'
        '      </action>\n'
        '    </keybind>\n'
        '    <keybind key="W-S-space">\n'
        '      <action name="Execute" command="sios ui --summon --voice" />\n'
        '      <action name="ForEach">\n'
        '        <query identifier="org.sios.BreathShell" title="Ask SiOS" />\n'
        '        <then>\n'
        '          <action name="Focus" />\n'
        '          <action name="Raise" />\n'
        '        </then>\n'
        '      </action>\n'
        '    </keybind>\n'
        + htt_xml
        + '  </keyboard>\n'
        '</labwc_config>\n'
    )


@dataclass
class CommandOverlayHandles:
    """Widget references for the compact omnipresent command overlay."""

    backdrop: Any
    card: Any
    entry: Any
    mic_btn: Any
    ctx_badge: Any
    progress_box: Any
    progress_lbl: Any
    reply_scroll: Any
    reply_lbl: Any
    confirm_row: Any
    yes_btn: Any
    no_btn: Any
    undo_btn: Any
    close_btn: Any
    voice_status_lbl: Any = None
    live_transcript_lbl: Any = None
    prior_focus: Any = None


def build_command_overlay(
    Gtk: Any,
    *,
    orb_widget: Any,
    on_submit: Callable[[str], None],
    on_mic: Callable[[], None],
    on_close: Callable[[], None],
    on_confirm: Callable[[bool], None],
    on_undo: Callable[[], None],
    on_mic_press: Callable[[], None] | None = None,
    on_mic_release: Callable[[], None] | None = None,
) -> CommandOverlayHandles:
    """Construct the frosted-glass command overlay widget tree."""
    backdrop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    backdrop.add_css_class("sios-cmd-backdrop")
    backdrop.set_hexpand(True)
    backdrop.set_vexpand(True)
    backdrop.set_halign(Gtk.Align.FILL)
    backdrop.set_valign(Gtk.Align.FILL)
    backdrop.set_visible(False)

    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    card.add_css_class("sios-cmd-card")
    card.set_halign(Gtk.Align.CENTER)
    card.set_valign(Gtk.Align.START)
    card.set_margin_top(68)
    card.set_size_request(560, -1)

    # Dismiss when clicking on the backdrop outside the glass card
    bg_click = Gtk.GestureClick()
    bg_click.set_button(1)

    def _on_backdrop_click(_g: Any, _n: int, x: float, y: float) -> None:
        try:
            picked = backdrop.pick(x, y, Gtk.PickFlags.DEFAULT)
            cur = picked
            while cur is not None:
                if cur is card:
                    return
                cur = cur.get_parent()
        except Exception:
            pass
        on_close()

    bg_click.connect("pressed", _on_backdrop_click)
    backdrop.add_controller(bg_click)

    # Header row: orb + title + context badge + close button
    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    hdr.set_valign(Gtk.Align.CENTER)
    if orb_widget is not None:
        hdr.append(orb_widget)
    title_lbl = Gtk.Label(label="Ask SiOS")
    title_lbl.add_css_class("sios-cmd-title")
    hdr.append(title_lbl)

    ctx_badge = Gtk.Label(label="Talk")
    ctx_badge.add_css_class("sios-cmd-ctx-badge")
    ctx_badge.set_hexpand(True)
    ctx_badge.set_halign(Gtk.Align.START)
    hdr.append(ctx_badge)

    voice_status_lbl = Gtk.Label(label="")
    voice_status_lbl.add_css_class("sios-cmd-listening-pill")
    voice_status_lbl.set_visible(False)
    hdr.append(voice_status_lbl)

    close_btn = Gtk.Button(label="Esc")
    close_btn.add_css_class("sios-subtle-pill")
    close_btn.set_tooltip_text("Dismiss overlay (Esc)")
    close_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Close Ask SiOS overlay"])
    close_btn.connect("clicked", lambda _b: on_close())
    hdr.append(close_btn)
    card.append(hdr)

    # Input row: text entry + push-to-talk Mic button + Send button
    input_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    entry = Gtk.Entry()
    entry.add_css_class("sios-cmd-entry")
    entry.set_hexpand(True)
    entry.set_placeholder_text("Ask SiOS…")
    entry.update_property([Gtk.AccessibleProperty.LABEL], ["Ask SiOS command input"])

    def _activate(_e: Any) -> None:
        txt = entry.get_text().strip()
        if not txt:
            return
        entry.set_text("")
        on_submit(txt)

    entry.connect("activate", _activate)
    input_row.append(entry)

    mic_btn = Gtk.Button(label="Mic")
    mic_btn.add_css_class("sios-pill-btn")
    mic_btn.set_tooltip_text("Hold to talk (or tap to toggle)")
    mic_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Hold to talk microphone"])
    if on_mic_press is not None and on_mic_release is not None:
        mic_click = Gtk.GestureClick()
        mic_click.set_button(1)
        try:
            mic_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        except Exception:
            pass
        mic_click.connect("pressed", lambda _g, _n, _x, _y: on_mic_press())
        mic_click.connect("released", lambda _g, _n, _x, _y: on_mic_release())
        mic_btn.add_controller(mic_click)
    else:
        mic_btn.connect("clicked", lambda _b: on_mic())
    input_row.append(mic_btn)

    ask_btn = Gtk.Button(label="Ask")
    ask_btn.add_css_class("sios-pill-btn-accent")
    ask_btn.connect("clicked", lambda _b: _activate(entry))
    input_row.append(ask_btn)
    card.append(input_row)

    live_transcript_lbl = Gtk.Label(label="")
    live_transcript_lbl.add_css_class("sios-cmd-transcript")
    live_transcript_lbl.set_xalign(0.0)
    live_transcript_lbl.set_wrap(True)
    live_transcript_lbl.set_visible(False)
    card.append(live_transcript_lbl)

    # Live multi-step progress row (hidden when idle)
    progress_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    progress_box.add_css_class("sios-cmd-progress-box")
    progress_box.set_visible(False)
    progress_lbl = Gtk.Label(label="")
    progress_lbl.add_css_class("sios-cmd-progress-lbl")
    progress_lbl.set_wrap(True)
    progress_lbl.set_xalign(0.0)
    progress_box.append(progress_lbl)
    card.append(progress_box)

    # Inline scrollable reply area
    reply_scroll = Gtk.ScrolledWindow()
    reply_scroll.add_css_class("sios-cmd-reply-scroll")
    reply_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    reply_scroll.set_propagate_natural_height(True)
    reply_scroll.set_max_content_height(220)
    reply_scroll.set_visible(False)
    reply_lbl = Gtk.Label(label="")
    reply_lbl.add_css_class("sios-cmd-reply-text")
    reply_lbl.set_wrap(True)
    reply_lbl.set_xalign(0.0)
    reply_lbl.set_selectable(True)
    reply_scroll.set_child(reply_lbl)
    card.append(reply_scroll)

    # Inline Yes / No confirmation row + Undo button
    confirm_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    confirm_row.set_halign(Gtk.Align.END)
    confirm_row.set_visible(False)
    no_btn = Gtk.Button(label="No")
    no_btn.add_css_class("sios-pill-btn")
    no_btn.connect("clicked", lambda _b: on_confirm(False))
    yes_btn = Gtk.Button(label="Yes, go ahead")
    yes_btn.add_css_class("sios-pill-btn-accent")
    yes_btn.connect("clicked", lambda _b: on_confirm(True))
    confirm_row.append(no_btn)
    confirm_row.append(yes_btn)
    card.append(confirm_row)

    undo_btn = Gtk.Button(label="Undo last chain")
    undo_btn.add_css_class("sios-subtle-pill")
    undo_btn.set_halign(Gtk.Align.END)
    undo_btn.set_visible(False)
    undo_btn.connect("clicked", lambda _b: on_undo())
    card.append(undo_btn)

    backdrop.append(card)
    return CommandOverlayHandles(
        backdrop=backdrop,
        card=card,
        entry=entry,
        mic_btn=mic_btn,
        ctx_badge=ctx_badge,
        progress_box=progress_box,
        progress_lbl=progress_lbl,
        reply_scroll=reply_scroll,
        reply_lbl=reply_lbl,
        confirm_row=confirm_row,
        yes_btn=yes_btn,
        no_btn=no_btn,
        undo_btn=undo_btn,
        close_btn=close_btn,
        voice_status_lbl=voice_status_lbl,
        live_transcript_lbl=live_transcript_lbl,
    )


@dataclass
class FloatingOverlayHandles:
    """Dedicated compact floating Ask SiOS window (layer-shell OVERLAY or undecorated always-on-top)."""

    window: Any
    handles: CommandOverlayHandles
    backend: str  # "gtk4-layer-shell" | "floating-window"
    layer_shell: Any = None

    def show(self) -> None:
        self.handles.backdrop.set_visible(True)
        if self.layer_shell is not None:
            try:
                self.layer_shell.set_keyboard_mode(self.window, self.layer_shell.KeyboardMode.EXCLUSIVE)
            except Exception:
                pass
        self.window.set_visible(True)
        try:
            self.window.present()
        except Exception:
            pass

    def hide(self) -> None:
        if self.layer_shell is not None:
            try:
                self.layer_shell.set_keyboard_mode(self.window, self.layer_shell.KeyboardMode.NONE)
            except Exception:
                pass
        self.handles.backdrop.set_visible(False)
        self.window.set_visible(False)

    def is_visible(self) -> bool:
        try:
            return bool(self.window.get_visible())
        except Exception:
            return False


def build_floating_command_overlay(
    Gtk: Any,
    *,
    app: Any,
    orb_widget: Any,
    on_submit: Callable[[str], None],
    on_mic: Callable[[], None],
    on_close: Callable[[], None],
    on_confirm: Callable[[bool], None],
    on_undo: Callable[[], None],
    on_mic_press: Callable[[], None] | None = None,
    on_mic_release: Callable[[], None] | None = None,
    on_key_pressed: Callable[..., bool] | None = None,
    on_key_released: Callable[..., None] | None = None,
    layer_shell: Any | None = None,
) -> FloatingOverlayHandles:
    """Build a compact floating Ask SiOS window that leaves the app underneath visible."""
    win = Gtk.Window(application=app, title="Ask SiOS")
    win.add_css_class("sios-floating-overlay-win")
    win.set_decorated(False)
    try:
        win.set_hide_on_close(True)
    except Exception:
        pass

    handles = build_command_overlay(
        Gtk,
        orb_widget=orb_widget,
        on_submit=on_submit,
        on_mic=on_mic,
        on_close=on_close,
        on_confirm=on_confirm,
        on_undo=on_undo,
        on_mic_press=on_mic_press,
        on_mic_release=on_mic_release,
    )
    handles.backdrop.remove_css_class("sios-cmd-backdrop")
    handles.backdrop.add_css_class("sios-floating-backdrop")

    ls = layer_shell if layer_shell is not None else detect_layer_shell()
    backend = "floating-window"
    if ls is not None:
        try:
            ls.init_for_window(win)
            ls.set_layer(win, ls.Layer.OVERLAY)
            ls.set_namespace(win, "sios-ask-overlay")
            for edge in (ls.Edge.TOP, ls.Edge.BOTTOM, ls.Edge.LEFT, ls.Edge.RIGHT):
                ls.set_anchor(win, edge, True)
            ls.set_keyboard_mode(win, ls.KeyboardMode.NONE)
            backend = "gtk4-layer-shell"
        except Exception:
            ls = None
            backend = "floating-window"

    if backend == "floating-window":
        try:
            win.set_resizable(False)
            win.set_default_size(580, -1)
            handles.card.set_margin_top(0)
        except Exception:
            pass

    win.set_child(handles.backdrop)

    if on_key_pressed is not None or on_key_released is not None:
        key_ctrl = Gtk.EventControllerKey()
        if on_key_pressed is not None:
            key_ctrl.connect("key-pressed", on_key_pressed)
        if on_key_released is not None:
            key_ctrl.connect("key-released", on_key_released)
        win.add_controller(key_ctrl)

    try:
        win.connect("close-request", lambda _w: (on_close(), True)[1])
    except Exception:
        pass

    win.set_visible(False)
    return FloatingOverlayHandles(window=win, handles=handles, backend=backend, layer_shell=ls)


def set_overlay_thinking(handles: Any, thinking: bool, *, label: str = "Thinking…") -> bool:
    """Show or clear a non-blocking thinking indicator on the command overlay."""
    if handles is None:
        return False
    lbl = getattr(handles, "voice_status_lbl", None)
    if lbl is None:
        return False
    if thinking:
        lbl.set_label(label or "Thinking…")
        lbl.set_visible(True)
    else:
        lbl.set_label("")
        lbl.set_visible(False)
    return True


def start_overlay_still_thinking_timer(handles: Any, *, delay_s: float = 1.2) -> Any:
    """After delay_s, update the overlay indicator to 'Still thinking…'; returns a cancel callable."""
    import threading

    cancelled = threading.Event()

    def _fire() -> None:
        if not cancelled.is_set():
            set_overlay_thinking(handles, True, label="Still thinking…")

    timer = threading.Timer(max(0.05, float(delay_s)), _fire)
    timer.daemon = True
    timer.start()

    def _cancel() -> None:
        cancelled.set()
        timer.cancel()

    return _cancel
