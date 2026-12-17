#!/usr/bin/env python3
"""Native GTK4/libadwaita front-end for the AJAZZ AK870.

The protocol lives in ak870.py.  This file only builds the native UI, so the
CLI and the web UI keep working unchanged.

    python3 ak870_native.py
    ak870 native
"""
from __future__ import annotations

import copy
import io
import json
import os
import sys
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from ak870 import (  # noqa: E402
    CONSUMER_USAGES,
    EFFECTS,
    KEY_USAGES,
    MEDIA_USAGES,
    MOUSE_BUTTONS,
    MUSIC_BACKGROUNDS,
    MUSIC_RHYTHM_FALLBACK,
    MUSIC_RHYTHMS,
    REALTIME_MODES,
    SHORTCUTS,
    Controller,
    DeviceError,
    action_macro,
    clamp,
    decode_action,
    encode_action_text,
    load_layout,
    parse_hex_color,
    rgb565_bytes,
    rgb565_bytes_to_image,
    rgb_hex,
    screen_buffer_from_frames,
    screen_frames_from_file,
    screen_frames_to_gif,
    write_autostart,
)

APP_ID = "io.github.ak870linux.Ak870"

ACTION_TYPES = [
    ("Default", "default"),
    ("Disabled", "disabled"),
    ("Key", "key"),
    ("Combo", "combo"),
    ("Media", "media"),
    ("Consumer", "consumer"),
    ("Mouse", "mouse"),
    ("Wheel", "wheel"),
    ("Shortcut", "shortcut"),
    ("Macro", "macro"),
    ("Multi-key", "multi"),
    ("Vendor custom function", "vendor"),
    ("Raw hex", "raw"),
]

ACTION_PREFIX = {
    "key": "key:", "combo": "combo:", "raw": "raw:", "media": "media:",
    "consumer": "consumer:", "mouse": "mouse:", "wheel": "wheel:",
    "shortcut": "shortcut:", "macro": "macro:", "multi": "multi:",
    "vendor": "vendor:",
}

SWATCH_COLORS = ["ff0000", "ff7f00", "ffff00", "00ff00", "00ffff",
                 "0000ff", "ff00ff", "ffffff"]


def rgb_of_rgba(rgba):
    return (round(rgba.red * 255), round(rgba.green * 255), round(rgba.blue * 255))


def rgba_of_rgb(rgb):
    r = Gdk.RGBA()
    r.red, r.green, r.blue = (c / 255 for c in rgb)
    r.alpha = 1.0
    return r


def label(text, dim=False):
    w = Gtk.Label(label=text)
    w.set_xalign(0)
    w.set_wrap(True)
    if dim:
        w.add_css_class("dim-label")
    return w


def scale(minimum, maximum, step, value):
    w = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, minimum, maximum, step)
    w.set_draw_value(True)
    w.set_value_pos(Gtk.PositionType.RIGHT)
    w.set_size_request(190, -1)
    w.set_value(value)
    return w


def button(text, on_click=None, suggested=False, destructive=False, flat=False):
    b = Gtk.Button(label=text)
    if suggested:
        b.add_css_class("suggested-action")
    if destructive:
        b.add_css_class("destructive-action")
    if flat:
        b.add_css_class("flat")
    if on_click:
        b.connect("clicked", lambda *_: on_click())
    return b


def prompt_text(parent, title, initial, on_ok, placeholder=""):
    win = Gtk.Window(transient_for=parent, modal=True, title=title)
    win.set_default_size(380, -1)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    for side in ("top", "bottom", "start", "end"):
        getattr(box, "set_margin_" + side)(16)
    entry = Gtk.Entry()
    entry.set_text(initial or "")
    entry.set_placeholder_text(placeholder)
    entry.set_activates_default(True)
    box.append(entry)
    row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
    row.append(button("Cancel", win.close))
    ok = button("OK", None, suggested=True)
    ok.set_can_default(True)
    row.append(ok)
    box.append(row)
    win.set_child(box)
    win.set_default_widget(ok)

    def commit(*_):
        text = entry.get_text().strip()
        if text:
            win.close()
            on_ok(text)

    ok.connect("clicked", commit)
    entry.connect("activate", commit)
    win.present()
    return win


def confirm(parent, title, body, on_yes, ok_label="Confirm", destructive=True):
    dlg = Adw.MessageDialog(transient_for=parent, heading=title, body=body)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("ok", ok_label)
    if destructive:
        dlg.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
    dlg.set_default_response("cancel")
    dlg.set_close_response("cancel")
    dlg.connect("response", lambda _d, resp: on_yes() if resp == "ok" else None)
    dlg.present()


def choose_file(parent, title, patterns, on_path):
    d = Gtk.FileDialog()
    d.set_title(title)
    filt = Gtk.FileFilter()
    filt.set_name(" / ".join(patterns))
    for pat in patterns:
        filt.add_pattern(pat)
    store = Gio.ListStore.new(Gtk.FileFilter)
    store.append(filt)
    d.set_filters(store)
    d.set_default_filter(filt)

    def done(dlg, result):
        try:
            gfile = dlg.open_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        if path:
            on_path(path)

    d.open(parent, None, done)


def save_file(parent, title, name, writer, on_done=None):
    d = Gtk.FileDialog()
    d.set_title(title)
    d.set_initial_name(name)

    def done(dlg, result):
        try:
            gfile = dlg.save_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        if not path:
            return
        try:
            writer(Path(path))
        except Exception as e:  # noqa: BLE001
            if on_done:
                on_done(False, str(e))
            return
        if on_done:
            on_done(True, path)

    d.save(parent, None, done)


class Keyboard(Gtk.DrawingArea):
    """Draws the layout, maps pointer coordinates to keys, and previews colours."""

    def __init__(self, layout, on_key=None, paint_mode=False, on_paint=None,
                 on_paint_end=None):
        super().__init__()
        self.keys = layout["keys"]
        self.on_key = on_key
        self.on_paint = on_paint
        self.on_paint_end = on_paint_end
        self.paint_mode = paint_mode
        self.colors = {}
        self.selected = None
        self.highlight = set()
        self.badges = {}
        self._drag_start = None
        self._dragged = False

        xs = [k["rect"][0] for k in self.keys] + [k["rect"][0] + k["rect"][2] for k in self.keys]
        ys = [k["rect"][1] for k in self.keys] + [k["rect"][1] + k["rect"][3] for k in self.keys]
        self.bounds = (min(xs), min(ys), max(xs), max(ys))

        self.set_content_height(280)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

        click = Gtk.GestureClick()
        click.connect("pressed", self._pressed)
        self.add_controller(click)

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        drag.connect("drag-end", self._drag_end)
        self.add_controller(drag)

    def set_colors(self, colors):
        self.colors = dict(colors)
        self.queue_draw()

    def select(self, idx):
        self.selected = idx
        self.queue_draw()

    def set_highlight(self, idxs):
        self.highlight = set(idxs)
        self.queue_draw()

    def set_badges(self, badges):
        self.badges = dict(badges)
        self.queue_draw()

    def _transform(self):
        w, h = self.get_width(), self.get_height()
        x0, y0, x1, y1 = self.bounds
        pad = 8
        sw, sh = max(1, x1 - x0), max(1, y1 - y0)
        s = min((w - 2 * pad) / sw, (h - 2 * pad) / sh)
        ox = (w - sw * s) / 2 - x0 * s
        oy = (h - sh * s) / 2 - y0 * s
        return s, ox, oy

    def key_at(self, x, y):
        s, ox, oy = self._transform()
        for k in reversed(self.keys):
            rx, ry, rw, rh = k["rect"]
            if ox + rx * s <= x <= ox + (rx + rw) * s and oy + ry * s <= y <= oy + (ry + rh) * s:
                return k["index"]
        return None

    def _pressed(self, gesture, n_press, x, y):
        if gesture.get_current_button() != 1:
            return
        idx = self.key_at(x, y)
        if idx is None:
            return
        self.select(idx)
        if self.on_key:
            self.on_key(idx)

    def _drag_begin(self, gesture, x, y):
        self._drag_start = (x, y)
        self._dragged = False
        if self.paint_mode and self.on_paint:
            idx = self.key_at(x, y)
            if idx is not None:
                self._dragged = True
                self.on_paint(idx)

    def _drag_update(self, gesture, ox, oy):
        if not self.paint_mode or not self.on_paint or not self._drag_start:
            return
        idx = self.key_at(self._drag_start[0] + ox, self._drag_start[1] + oy)
        if idx is not None:
            self.on_paint(idx)

    def _drag_end(self, gesture, ox, oy):
        if self._dragged and self.on_paint_end:
            self.on_paint_end()
        self._drag_start = None
        self._dragged = False

    def _draw(self, area, cr, width, height):
        cr.set_source_rgb(0.09, 0.09, 0.11)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        s, ox, oy = self._transform()
        font = max(6.5, min(12.0, 9.5 * s))
        for k in self.keys:
            rx, ry, rw, rh = k["rect"]
            x, y, w, h = ox + rx * s, oy + ry * s, rw * s, rh * s
            color = self.colors.get(k["index"])
            cr.rectangle(x, y, w, h)
            if color:
                cr.set_source_rgb(*(c / 255 for c in color))
            else:
                cr.set_source_rgb(0.74, 0.74, 0.88)
            cr.fill_preserve()
            cr.set_line_width(1.0)
            if k["index"] in self.highlight or k["index"] == self.selected:
                cr.set_source_rgb(1.0, 0.48, 0.0)
                cr.set_line_width(2.2)
            else:
                cr.set_source_rgb(0.45, 0.45, 0.55)
            cr.stroke()

            dark_text = not color or (0.299 * color[0] + 0.587 * color[1] +
                                      0.114 * color[2]) > 150
            if dark_text:
                cr.set_source_rgb(0.08, 0.08, 0.12)
            else:
                cr.set_source_rgb(0.94, 0.94, 0.96)
            cr.select_font_face("DejaVu Sans", 0, 0)
            cr.set_font_size(font)
            text = k["label"]
            ext = cr.text_extents(text)
            badge = self.badges.get(k["index"], "")
            if ext.width <= w - 3:
                ty = y + (h / 2 if badge else h + ext.height) / 2 - ext.y_bearing
                if badge:
                    ty = y + h * 0.41 - ext.y_bearing
                cr.move_to(x + (w - ext.width) / 2 - ext.x_bearing, ty)
                cr.show_text(text)
            if badge:
                cr.set_font_size(max(5.0, font * 0.62))
                btxt = badge if len(badge) <= 10 else badge[:9] + "…"
                bext = cr.text_extents(btxt)
                if bext.width <= w - 2:
                    cr.set_source_rgb(0.72, 0.20, 0.0)
                    cr.move_to(x + (w - bext.width) / 2 - bext.x_bearing,
                               y + h - 3 - bext.y_bearing)
                    cr.show_text(btxt)


class Ak870Window(Adw.ApplicationWindow):
    def __init__(self, app, controller):
        super().__init__(application=app, title="AJAZZ AK870")
        self.controller = controller
        self.layout = controller.layout
        self.state = controller.state
        self.busy = False
        self.active_layer = "base"
        self.profiles = self.state.get("profiles") or [
            {"name": "My Exclusive Config 1", "keymap": copy.deepcopy(self.state["keymap"])}]
        self.profile = clamp(int(self.state.get("profile", 0)), 0, len(self.profiles) - 1)
        self._profile_loading = False
        self._rec_active = False
        self._tft_playing = False
        self._tft_timer = None
        self._tft_dragging = None
        self._tft_inited = False
        self._ul_loading = False
        self._rt_loading = False
        self._mu_loading = False
        self._rec_mode = "interval"
        self._rec_default = 10
        self._rec_last = 0
        self._rec_events = None

        self.set_default_size(1280, 840)
        self.set_icon_name("ajazz-ak870-keyboard-driver")
        self.connect("close-request", self._on_close)

        self.toast_overlay = Adw.ToastOverlay()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(root)
        self.set_content(self.toast_overlay)

        header = Adw.HeaderBar()
        self.status_label = Gtk.Label(label="")
        self.status_label.add_css_class("heading")
        self.status_label.set_margin_start(8)
        header.pack_start(self.status_label)
        self.battery_label = Gtk.Label(label="")
        self.battery_label.add_css_class("heading")
        self.battery_label.set_margin_start(12)
        self.battery_label.set_visible(False)
        header.pack_start(self.battery_label)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh.set_tooltip_text("Reconnect / refresh status")
        refresh.connect("clicked", lambda *_: self.refresh_status())
        header.pack_end(refresh)
        root.append(header)

        self.banner = Adw.Banner(title="Keyboard not found — connect it over USB")
        self.banner.set_revealed(False)
        root.append(self.banner)

        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        body.set_vexpand(True)
        self.stack = Gtk.Stack()
        self.stack.set_hexpand(True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        sidebar = Gtk.StackSidebar()
        sidebar.set_stack(self.stack)
        sidebar.set_size_request(238, -1)
        sidebar.add_css_class("navigation-sidebar")
        body.append(sidebar)
        body.append(self.stack)
        root.append(body)

        self._build_config()
        self._build_macro()
        self._build_lighting()
        self._build_tft()
        self._build_userlight()
        self._build_realtime()
        self._build_music()
        self._build_settings()

        key_ctl = Gtk.EventControllerKey()
        key_ctl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctl.connect("key-pressed", self._on_record_key_press)
        key_ctl.connect("key-released", self._on_record_key_release)
        self.add_controller(key_ctl)

        self._load_profile_list(select=self.profile)
        self._update_config_badges()
        self.refresh_status()
        self.refresh_battery()
        GLib.timeout_add_seconds(60, self.refresh_battery)

    # ------------------------------------------------------------------ util
    def _on_close(self, *_args):
        if self._tft_timer:
            GLib.source_remove(self._tft_timer)
            self._tft_timer = None
        self.get_application().quit()
        return False

    def toast(self, text):
        self.toast_overlay.add_toast(Adw.Toast(title=text))

    def run_async(self, fn, on_ok, busy_text, on_err=None):
        if self.busy:
            self.toast("Please wait for the current operation to finish")
            return
        self.busy = True
        self.status_label.set_text(busy_text)

        def worker():
            try:
                result = fn()
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._async_done, None, e, on_ok, on_err)
            else:
                GLib.idle_add(self._async_done, result, None, on_ok, on_err)

        threading.Thread(target=worker, daemon=True).start()

    def _async_done(self, result, error, on_ok, on_err):
        self.busy = False
        self.status_label.set_text("")
        if error is not None:
            if on_err:
                on_err(error)
            else:
                self.toast(str(error))
            self.refresh_status()
        elif on_ok:
            on_ok(result)
        return False

    def refresh_status(self):
        try:
            st = self.controller.status()
        except Exception as e:  # noqa: BLE001
            self.status_label.set_text("status error")
            self.banner.set_title("Cannot read HID devices: %s" % e)
            self.banner.set_revealed(True)
            return
        self.banner.set_revealed(not st["connected"])
        if st["connected"]:
            name = st["name"] or "connected"
            self.status_label.set_text(name + (" · 2.4 GHz" if st["transport"] == "2.4g" else ""))
        else:
            self.status_label.set_text("not connected")

    def refresh_battery(self):
        def worker():
            GLib.idle_add(self._set_battery, self.controller.battery())

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _set_battery(self, level):
        if level is None:
            self.battery_label.set_visible(False)
        else:
            self.battery_label.set_text("Battery %d%%" % level)
            self.battery_label.set_visible(True)
        return False

    def _page(self, title):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(18)
        box.set_margin_end(18)
        self.stack.add_titled(box, title.lower().replace(" ", "-"), title)
        return box

    def _listbox(self, on_select=None):
        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.SINGLE)
        if on_select:
            lb.connect("row-selected", on_select)
        wrapper = Gtk.ScrolledWindow()
        wrapper.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        wrapper.set_vexpand(True)
        wrapper.set_child(lb)
        return lb, wrapper

    def _fill_listbox(self, lb, names, select=None):
        lb.remove_all()
        for name in names:
            row = Gtk.ListBoxRow()
            lbl = Gtk.Label(label=name)
            lbl.set_xalign(0)
            lbl.set_margin_top(7)
            lbl.set_margin_bottom(7)
            lbl.set_margin_start(10)
            lbl.set_margin_end(10)
            lbl.set_ellipsize(3)
            row.set_child(lbl)
            lb.append(row)
        if select is not None and 0 <= select < len(names):
            lb.select_row(lb.get_row_at_index(select))

    def _tool_row(self, *buttons):
        row = Gtk.Box(spacing=2)
        for b in buttons:
            b.add_css_class("flat")
            row.append(b)
        return row

    # ------------------------------------------------------- exclusive config
    def _build_config(self):
        page = self._page("My Exclusive Config")
        split = Gtk.Box(spacing=18)
        split.set_vexpand(True)
        page.append(split)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_size_request(238, -1)
        tools = self._tool_row(
            button("+", lambda: self._new_profile(False)),
            button("⧉", lambda: self._new_profile(True)),
            button("✎", self._rename_profile),
            button("✕", self._delete_profile),
            button("⇩", self._import_profile),
            button("⇧", self._export_profile),
        )
        left.append(tools)
        self.profile_list, sw = self._listbox(self._profile_selected)
        left.append(sw)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_hexpand(True)
        top = Gtk.Box(spacing=20)
        top.set_halign(Gtk.Align.CENTER)
        self.layer_row = Gtk.DropDown.new_from_strings(["Top Layer", "Fn Layer"])
        self.layer_row.connect("notify::selected", self._layer_changed)
        top.append(self.layer_row)
        self.fn_momentary = Gtk.ToggleButton(label="Momentary")
        self.fn_toggle = Gtk.ToggleButton(label="Toggle")
        self.fn_toggle.set_group(self.fn_momentary)
        self.fn_momentary.connect("clicked", lambda *_: self._set_fn_mode("momentary"))
        self.fn_toggle.connect("clicked", lambda *_: self._set_fn_mode("toggle"))
        top.append(self.fn_momentary)
        top.append(self.fn_toggle)
        right.append(top)

        self.km_board = Keyboard(self.layout, on_key=self.open_remap)
        self.km_board.set_vexpand(True)
        right.append(self.km_board)
        right.append(label("Click a key to assign an action. Top Layer = base keymap, "
                           "Fn Layer = Fn keymap. Profiles swap both layers on the keyboard.",
                           dim=True))
        split.append(right)

    def _sync_profile_snapshot(self):
        if 0 <= self.profile < len(self.profiles):
            self.profiles[self.profile]["keymap"] = copy.deepcopy(self.state["keymap"])

    def _load_profile_list(self, select=None):
        self._profile_loading = True
        self._fill_listbox(self.profile_list, [p["name"] for p in self.profiles],
                           self.profile if select is None else select)
        self._profile_loading = False

    def _profile_selected(self, _lb, row):
        if self._profile_loading or row is None:
            return
        idx = row.get_index()
        if idx != self.profile:
            self._activate_profile(idx)

    def _activate_profile(self, idx):
        if not 0 <= idx < len(self.profiles) or idx == self.profile:
            return
        self._sync_profile_snapshot()
        old = self.profile
        target = copy.deepcopy(self.profiles[idx]["keymap"])

        def work():
            with self.controller.device() as d:
                for layer in ("base", "fn"):
                    live = {i: e for i, e in enumerate(target[layer])
                            if e != [0, 0, 0, 0]}
                    if not d.set_keymap(layer, live):
                        raise RuntimeError("profile keymap upload failed")
            return True

        def done(_ok):
            self.profile = idx
            self.state["profile"] = idx
            self.state["keymap"] = copy.deepcopy(target)
            self.state["profiles"] = self.profiles
            self.controller.save()
            self._update_config_badges()
            self.toast("Switched to %s" % self.profiles[idx]["name"])

        def err(error):
            self._load_profile_list(select=old)
            self.toast(str(error))

        self.run_async(work, done, "Switching profile…", on_err=err)

    def _new_profile(self, copy_mode):
        self._sync_profile_snapshot()
        n = len(self.profiles) + 1
        if copy_mode:
            name = self.profiles[self.profile]["name"] + " Copy"
        else:
            name = "My Exclusive Config %d" % n
        self.profiles.append({"name": name[:64],
                              "keymap": copy.deepcopy(self.state["keymap"])})
        idx = len(self.profiles) - 1
        self.profile = idx
        self.state["profile"] = idx
        self.state["profiles"] = self.profiles
        self.controller.save()
        self._load_profile_list(select=idx)
        self.toast("Created %s" % name)

    def _rename_profile(self):
        cur = self.profiles[self.profile]

        def done(name):
            cur["name"] = name[:64]
            self.state["profiles"] = self.profiles
            self.controller.save()
            idx = self.profile
            self._load_profile_list(select=idx)
            self.toast("Renamed")

        prompt_text(self, "Rename config", cur["name"], done)

    def _delete_profile(self):
        if len(self.profiles) <= 1:
            self.toast("At least one config is required")
            return
        idx = self.profile
        name = self.profiles[idx]["name"]

        def do_delete():
            self._sync_profile_snapshot()
            old_profiles = self.profiles
            new_profiles = [p for i, p in enumerate(self.profiles) if i != idx]
            new_idx = min(idx, len(new_profiles) - 1)
            if idx != self.profile:
                self.profiles = new_profiles
                if idx < self.profile:
                    self.profile -= 1
                self.state["profile"] = self.profile
                self.state["profiles"] = self.profiles
                self.controller.save()
                self._load_profile_list(select=self.profile)
                self.toast("Config deleted")
                return
            target = copy.deepcopy(new_profiles[new_idx]["keymap"])

            def work():
                with self.controller.device() as d:
                    for layer in ("base", "fn"):
                        live = {i: e for i, e in enumerate(target[layer])
                                if e != [0, 0, 0, 0]}
                        if not d.set_keymap(layer, live):
                            raise RuntimeError("profile keymap upload failed")
                return True

            def done(_ok):
                self.profiles = new_profiles
                self.profile = new_idx
                self.state["profiles"] = self.profiles
                self.state["profile"] = new_idx
                self.state["keymap"] = copy.deepcopy(target)
                self.controller.save()
                self._load_profile_list(select=new_idx)
                self._update_config_badges()
                self.toast("Config deleted")

            def err(error):
                self.profiles = old_profiles
                self._load_profile_list(select=idx)
                self.toast(str(error))

            self.run_async(work, done, "Switching profile…", on_err=err)

        confirm(self, "Delete config", 'Delete "%s"? This removes the saved keymap for that config.' % name,
                do_delete, ok_label="Delete")

    def _export_profile(self):
        self._sync_profile_snapshot()
        cur = self.profiles[self.profile]
        data = {"name": cur["name"], "keymap": copy.deepcopy(self.state["keymap"])}

        def writer(path):
            path.write_text(json.dumps(data, indent=1))

        def done(ok, info):
            self.toast("Profile exported" if ok else "Export failed: %s" % info)

        save_file(self, "Export config", "ak870-profile.json", writer, done)

    def _import_profile(self):
        def load(path):
            try:
                obj = json.loads(Path(path).read_text())
                km = obj["keymap"]
                if not (isinstance(km, dict) and len(km["base"]) == 144 and len(km["fn"]) == 144):
                    raise ValueError("invalid keymap data")
            except Exception as e:  # noqa: BLE001
                self.toast("Import failed: %s" % e)
                return
            self._sync_profile_snapshot()
            name = str(obj.get("name") or "Imported Config")[:64]
            self.profiles.append({"name": name, "keymap": km})
            self.state["profiles"] = self.profiles
            self.controller.save()
            idx = len(self.profiles) - 1
            self._load_profile_list(select=self.profile)
            self.toast("Imported %s (select it to apply)" % name)

        choose_file(self, "Import config", ["*.json"], load)

    def _layer_changed(self, *_args):
        self.active_layer = "fn" if self.layer_row.get_selected() == 1 else "base"
        self._update_config_badges()

    def _update_config_badges(self):
        table = self.state["keymap"][self.active_layer]
        badges = {}
        for key in self.layout["keys"]:
            e = table[key["index"]] if key["index"] < len(table) else [0, 0, 0, 0]
            if e != [0, 0, 0, 0]:
                badges[key["index"]] = decode_action(e).get("text", "")
        self.km_board.set_badges(badges)
        prefs = self.state.get("prefs", {})
        toggle = prefs.get("fn_mode") == "toggle"
        self.fn_toggle.set_active(toggle)
        self.fn_momentary.set_active(not toggle)

    def _set_fn_mode(self, mode):
        prefs = self.state.setdefault("prefs", {})
        prefs["fn_mode"] = "toggle" if mode == "toggle" else "momentary"
        self.state["settings"]["fn_switch"] = 1 if mode == "toggle" else 0
        self.controller.save()
        self._update_config_badges()
        self.run_async(
            lambda: self._device_settings(self.state["settings"]),
            lambda ok: self.toast("Fn mode: %s" % mode) if ok else self.toast("Fn mode saved locally"),
            "Saving Fn mode…",
            on_err=lambda e: self.toast("Fn mode saved locally; keyboard write failed: %s" % e),
        )

    def _device_settings(self, kw):
        with self.controller.device() as d:
            return d.set_settings(**kw)

    def open_remap(self, idx):
        key = next((k for k in self.layout["keys"] if k["index"] == idx), None)
        title = key["label"] if key else "key %d" % idx
        layer = self.active_layer
        win = Gtk.Window(transient_for=self, modal=True, title="Remap %s" % title)
        win.set_default_size(480, -1)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.HeaderBar()
        cancel = button("Cancel", win.close)
        ok = button("Set", None, suggested=True)
        head.pack_start(cancel)
        head.pack_end(ok)
        win.set_titlebar(head)
        win.set_child(outer)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, "set_margin_" + side)(16)
        outer.append(body)
        body.append(label("Key %s, layer %s" % (title, "Fn" if layer == "fn" else "Top"), dim=True))
        type_row = Gtk.DropDown.new_from_strings([name for name, _ in ACTION_TYPES])
        body.append(type_row)
        entry = Gtk.Entry()
        entry.set_placeholder_text("c, ctrl+c, media:volup, mouse:left, shortcut:win+d, macro:0,1,1, multi:a,b, raw:02000600")
        body.append(entry)
        hint = label("Examples: c · ctrl+c · media:volup · mouse:left · wheel:up · "
                     "shortcut:win+d · macro:slot,mode,repeat · multi:a,b · raw:05030000. "
                     "Open Program / Website host actions are not supported by firmware.",
                     dim=True)
        body.append(hint)

        def commit(*_):
            kind = ACTION_TYPES[type_row.get_selected()][1]
            text = entry.get_text().strip()
            try:
                if kind == "default":
                    entry_value = [0, 0, 0, 0]
                elif kind == "disabled":
                    entry_value = [5, 3, 0, 0]
                else:
                    entry_value = encode_action_text(ACTION_PREFIX[kind] + text)
            except (ValueError, KeyError) as e:
                self.toast(str(e))
                return
            table = self.state["keymap"][layer]
            old_entry = copy.deepcopy(table[idx])
            table[idx] = entry_value
            live = {i: e for i, e in enumerate(table) if e != [0, 0, 0, 0]}
            win.close()

            def work():
                with self.controller.device() as d:
                    return d.set_keymap(layer, live)

            def done(result):
                if result:
                    self._sync_profile_snapshot()
                    self.state["profiles"] = self.profiles
                    self.controller.save()
                    self._update_config_badges()
                    self.toast("Remapped %s" % title)
                else:
                    table[idx] = old_entry
                    self.toast("keymap upload failed")

            def err(error):
                table[idx] = old_entry
                self._update_config_badges()
                self.toast(str(error))

            self.run_async(work, done, "Uploading keymap…", on_err=err)

        ok.connect("clicked", commit)
        entry.connect("activate", commit)
        win.present()

    # --------------------------------------------------------------- macro
    def _build_macro(self):
        page = self._page("Macro Manager")
        split = Gtk.Box(spacing=18)
        split.set_vexpand(True)
        page.append(split)

        self.macros = self.state.setdefault("macros", [])
        self.macro_index = 0 if self.macros else -1
        self.macro_sel = -1
        self._macro_loading = False

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_size_request(238, -1)
        left.append(self._tool_row(
            button("+", lambda: self._macro_new(False)),
            button("⧉", lambda: self._macro_new(True)),
            button("✎", self._macro_rename),
            button("✕", self._macro_delete),
            button("⇩", self._macro_import),
            button("⇧", self._macro_export),
        ))
        left.append(label("Input Record List", dim=False))
        self.macro_list, sw = self._listbox(self._macro_selected)
        left.append(sw)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_hexpand(True)
        right.append(label("Edit Recorded Macro File", dim=False))
        row = Gtk.Box(spacing=10)
        self.macro_name = Gtk.Entry()
        self.macro_name.set_placeholder_text("Macro name")
        self.macro_name.set_hexpand(True)
        self.macro_name.connect("changed", self._macro_fields_changed)
        self.macro_repeat = Gtk.SpinButton.new_with_range(1, 255, 1)
        self.macro_repeat.set_value(1)
        self.macro_repeat.connect("value-changed", self._macro_fields_changed)
        row.append(label("Name", dim=True))
        row.append(self.macro_name)
        row.append(label("Repeat", dim=True))
        row.append(self.macro_repeat)
        right.append(row)

        right.append(label("Insert Event", dim=False))
        ins = Gtk.Box(spacing=8)
        self.macro_evtype = Gtk.DropDown.new_from_strings(
            ["Key Down", "Key Up", "Mouse Down", "Mouse Up", "Delay", "Text"])
        self.macro_evtype.connect("notify::selected", lambda *_: self._macro_type_changed())
        ins.append(self.macro_evtype)
        self.macro_key = Gtk.Entry()
        self.macro_key.set_placeholder_text("key (c, f5, enter, 0x06)")
        self.macro_key.set_size_request(170, -1)
        ins.append(self.macro_key)
        self.macro_mouse = Gtk.DropDown.new_from_strings(["left", "right", "middle"])
        ins.append(self.macro_mouse)
        self.macro_delay = Gtk.SpinButton.new_with_range(10, 65535, 10)
        self.macro_delay.set_value(50)
        ins.append(self.macro_delay)
        self.macro_text = Gtk.Entry()
        self.macro_text.set_placeholder_text("Text to type")
        self.macro_text.set_hexpand(True)
        ins.append(self.macro_text)
        ins.append(button("Insert", self._macro_insert_event, suggested=True))
        right.append(ins)

        evhead = Gtk.Box(spacing=8)
        evhead.append(label("Action Record List", dim=False))
        self.macro_hint = label("", dim=True)
        self.macro_hint.set_hexpand(True)
        evhead.append(self.macro_hint)
        evhead.append(button("↑", lambda: self._macro_move_event(-1), flat=True))
        evhead.append(button("↓", lambda: self._macro_move_event(1), flat=True))
        evhead.append(button("✕", self._macro_delete_event, flat=True))
        right.append(evhead)
        self.macro_events, evsw = self._listbox(self._macro_event_selected)
        evsw.set_min_content_height(190)
        right.append(evsw)

        recrow = Gtk.Box(spacing=14)
        self.macro_rec_interval = Gtk.CheckButton(label="Record Input Interval Time")
        self.macro_rec_none = Gtk.CheckButton(label="Do Not Record Input Interval Time")
        self.macro_rec_default = Gtk.CheckButton(label="Default Interval")
        self.macro_rec_none.set_group(self.macro_rec_interval)
        self.macro_rec_default.set_group(self.macro_rec_interval)
        self.macro_rec_interval.set_active(True)
        self.macro_defint = Gtk.SpinButton.new_with_range(10, 1000, 10)
        self.macro_defint.set_value(10)
        recrow.append(self.macro_rec_interval)
        recrow.append(self.macro_rec_none)
        recrow.append(self.macro_rec_default)
        recrow.append(self.macro_defint)
        recrow.append(label("ms", dim=True))
        right.append(recrow)

        actrow = Gtk.Box(spacing=10)
        self.macro_rec_btn = button("Start Recording", self._toggle_macro_record, suggested=True)
        actrow.append(self.macro_rec_btn)
        actrow.append(label("Keyboard recording works while this window has focus. "
                            "Global mouse capture is OS-level and not available; insert mouse events manually.",
                            dim=True))
        right.append(actrow)

        bottom = Gtk.Box(spacing=10)
        bottom.append(button("Save / Upload Macro", self._macro_upload, suggested=True))
        bottom.append(button("Bind to selected key", self._macro_bind))
        self.macro_msg = label("", dim=True)
        self.macro_msg.set_hexpand(True)
        bottom.append(self.macro_msg)
        right.append(bottom)
        split.append(right)

        self._fill_macro_list()
        self._macro_type_changed()
        self._render_macro_editor()

    def _macro_cur(self):
        if 0 <= self.macro_index < len(self.macros):
            return self.macros[self.macro_index]
        return None

    def _fill_macro_list(self, select=None):
        self._macro_loading = True
        idx = self.macro_index if select is None else select
        self._fill_listbox(self.macro_list, [m.get("name", "Macro") for m in self.macros],
                           idx if self.macros else None)
        self._macro_loading = False

    def _macro_selected(self, _lb, row):
        if self._macro_loading or row is None:
            return
        self.macro_index = row.get_index()
        self.macro_sel = -1
        self._render_macro_editor()

    def _macro_type_changed(self):
        t = self.macro_evtype.get_selected()
        self.macro_key.set_visible(t in (0, 1))
        self.macro_mouse.set_visible(t in (2, 3))
        self.macro_delay.set_visible(t == 4)
        self.macro_text.set_visible(t == 5)

    def _macro_fields_changed(self, *_args):
        if self._macro_loading:
            return
        m = self._macro_cur()
        if not m:
            return
        name = self.macro_name.get_text().strip()
        if name:
            m["name"] = name[:64]
        m["repeat"] = clamp(int(self.macro_repeat.get_value()), 1, 255)
        m["default_delay"] = clamp(int(self.macro_defint.get_value()), 10, 65535)
        self._fill_macro_list(select=self.macro_index)

    def _render_macro_editor(self):
        m = self._macro_cur()
        self._macro_loading = True
        if not m:
            self.macro_name.set_text("")
            self.macro_repeat.set_value(1)
            self.macro_name.set_sensitive(False)
            self.macro_repeat.set_sensitive(False)
            self._fill_listbox(self.macro_events, [])
            self.macro_hint.set_text("Click + to create a macro.")
            self._macro_loading = False
            return
        self.macro_name.set_sensitive(True)
        self.macro_repeat.set_sensitive(True)
        self.macro_name.set_text(m.get("name", ""))
        self.macro_repeat.set_value(clamp(int(m.get("repeat", 1)), 1, 255))
        self.macro_defint.set_value(clamp(int(m.get("default_delay", 50)), 10, 1000))
        events = m.get("events") or []
        display = []
        for i, ev in enumerate(events):
            typ = ev.get("type", "?")
            if typ in ("key-down", "key-up"):
                text = "%s · %s" % (typ, ev.get("code", ""))
            elif typ in ("mouse-down", "mouse-up"):
                text = "%s · %s" % (typ, ev.get("button", "left"))
            elif typ == "delay":
                text = "Delay · %s ms" % ev.get("ms", 50)
            elif typ == "text":
                text = "Text · %r" % ev.get("text", "")
            else:
                text = str(typ)
            delay = ""
            if typ != "delay":
                nxt = events[i + 1] if i + 1 < len(events) else None
                delay = ("  (%s ms)" % nxt.get("ms")) if nxt and nxt.get("type") == "delay" else \
                    "  (%s ms default)" % m.get("default_delay", 50)
            display.append("%d.  %s%s" % (i + 1, text, delay))
        self._fill_listbox(self.macro_events, display,
                           self.macro_sel if 0 <= self.macro_sel < len(display) else None)
        self.macro_hint.set_text("Slot %s · %d event(s)%s" % (
            m.get("slot", 0), len(events),
            " · recording…" if self._rec_active else ""))
        self._macro_loading = False

    def _macro_event_selected(self, _lb, row):
        if self._macro_loading or row is None:
            return
        self.macro_sel = row.get_index()

    def _macro_new(self, copy_mode):
        used = {m.get("slot") for m in self.macros}
        slot = 0
        while slot in used and slot < 100:
            slot += 1
        if slot >= 100:
            self.toast("All 100 macro slots are in use")
            return
        m = self._macro_cur()
        if copy_mode and m:
            new = copy.deepcopy(m)
            new["slot"] = slot
            new["name"] = (m.get("name", "Macro") + " Copy")[:64]
        else:
            new = {"slot": slot, "name": "New Macro %d" % (slot + 1), "repeat": 1,
                   "default_delay": 50, "events": []}
        self.macros.append(new)
        self.macro_index = len(self.macros) - 1
        self.macro_sel = -1
        self.state["macros"] = self.macros
        self.controller.save()
        self._fill_macro_list()
        self._render_macro_editor()

    def _macro_rename(self):
        m = self._macro_cur()
        if not m:
            return

        def done(name):
            m["name"] = name[:64]
            self.controller.save()
            self._fill_macro_list(select=self.macro_index)
            self._render_macro_editor()

        prompt_text(self, "Rename macro", m.get("name", ""), done)

    def _macro_delete(self):
        m = self._macro_cur()
        if not m:
            return

        def do_delete():
            self.macros.pop(self.macro_index)
            self.macro_index = clamp(self.macro_index, 0, len(self.macros) - 1) if self.macros else -1
            self.macro_sel = -1
            self.state["macros"] = self.macros
            self.controller.save()
            self._fill_macro_list()
            self._render_macro_editor()

        confirm(self, "Delete macro", 'Delete "%s"?' % m.get("name", ""), do_delete, ok_label="Delete")

    def _macro_export(self):
        def writer(path):
            path.write_text(json.dumps({"macros": self.macros}, indent=1))

        save_file(self, "Export macros", "ak870-macros.json", writer,
                  lambda ok, info: self.toast("Macros exported" if ok else "Export failed: %s" % info))

    def _macro_import(self):
        def load(path):
            try:
                obj = json.loads(Path(path).read_text())
                items = obj if isinstance(obj, list) else obj.get("macros", [])
                if not isinstance(items, list):
                    raise ValueError("no macros in file")
                used = {m.get("slot") for m in self.macros}
                for item in items:
                    if not isinstance(item, dict) or not isinstance(item.get("events"), list):
                        continue
                    slot = clamp(int(item.get("slot", 0)), 0, 99)
                    if slot in used:
                        slot = 0
                        while slot in used and slot < 100:
                            slot += 1
                    if slot >= 100:
                        raise ValueError("no free macro slot")
                    self.macros.append({
                        "slot": slot,
                        "name": str(item.get("name") or "Imported Macro")[:64],
                        "repeat": clamp(int(item.get("repeat", 1)), 1, 255),
                        "default_delay": clamp(int(item.get("default_delay", 50)), 10, 65535),
                        "events": item["events"],
                    })
                    used.add(slot)
                self.state["macros"] = self.macros
                if self.macros:
                    self.macro_index = len(self.macros) - 1
                self.controller.save()
                self._fill_macro_list()
                self._render_macro_editor()
                self.toast("Macro imported")
            except Exception as e:  # noqa: BLE001
                self.toast("Import failed: %s" % e)

        choose_file(self, "Import macro", ["*.json"], load)

    def _macro_insert_event(self):
        m = self._macro_cur()
        if not m:
            self.toast("Create a macro first")
            return
        t = self.macro_evtype.get_selected()
        if t in (0, 1):
            code = self.macro_key.get_text().strip().lower()
            if not code:
                self.toast("Enter a key name or usage")
                return
            ev = {"type": "key-down" if t == 0 else "key-up", "code": code}
        elif t in (2, 3):
            ev = {"type": "mouse-down" if t == 2 else "mouse-up",
                  "button": ["left", "right", "middle"][self.macro_mouse.get_selected()]}
        elif t == 4:
            ev = {"type": "delay", "ms": clamp(int(self.macro_delay.get_value()), 10, 65535)}
        else:
            text = self.macro_text.get_text()
            if not text:
                self.toast("Enter text first")
                return
            ev = {"type": "text", "text": text}
        events = m.setdefault("events", [])
        pos = self.macro_sel + 1 if self.macro_sel >= 0 else len(events)
        events.insert(pos, ev)
        self.macro_sel = pos
        self.controller.save()
        self._render_macro_editor()

    def _macro_move_event(self, direction):
        m = self._macro_cur()
        events = m.get("events") if m else None
        if not events or not (0 <= self.macro_sel < len(events)):
            return
        j = self.macro_sel + direction
        if not (0 <= j < len(events)):
            return
        events[self.macro_sel], events[j] = events[j], events[self.macro_sel]
        self.macro_sel = j
        self.controller.save()
        self._render_macro_editor()

    def _macro_delete_event(self):
        m = self._macro_cur()
        events = m.get("events") if m else None
        if not events or not (0 <= self.macro_sel < len(events)):
            return
        events.pop(self.macro_sel)
        self.macro_sel = clamp(self.macro_sel - 1, -1, len(events) - 1)
        self.controller.save()
        self._render_macro_editor()

    def _append_record_event(self, ev):
        m = self._macro_cur()
        if not m:
            return
        events = m.setdefault("events", [])
        now = GLib.get_monotonic_time() / 1000.0
        elapsed = int(now - self._rec_last) if self._rec_last else 0
        self._rec_last = now
        events.append(ev)
        if self.macro_rec_interval.get_active():
            events.append({"type": "delay", "ms": clamp(max(10, elapsed), 10, 65535)})
        elif self.macro_rec_default.get_active():
            events.append({"type": "delay", "ms": clamp(int(self.macro_defint.get_value()), 10, 65535)})
        self._render_macro_editor()

    def _key_name_from_keyval(self, keyval):
        mapping = {
            "Return": "enter", "KP_Enter": "enter", "BackSpace": "backspace",
            "Escape": "esc", "Tab": "tab", "Caps_Lock": "capslock",
            "minus": "minus", "equal": "equal", "bracketleft": "lbracket",
            "bracketright": "rbracket", "backslash": "backslash",
            "semicolon": "semicolon", "apostrophe": "quote", "grave": "grave",
            "comma": "comma", "period": "period", "slash": "slash",
            "Left": "left", "Right": "right", "Up": "up", "Down": "down",
            "Control_L": "lctrl", "Control_R": "rctrl",
            "Shift_L": "lshift", "Shift_R": "rshift",
            "Alt_L": "lalt", "Alt_R": "ralt",
            "Meta_L": "lgui", "Meta_R": "rgui",
            "Insert": "insert", "Delete": "delete", "Home": "home", "End": "end",
            "Page_Up": "pgup", "Page_Down": "pgdn",
        }
        code = Gdk.keyval_to_unicode(keyval)
        if code:
            ch = chr(code).lower()
            if ch in KEY_USAGES:
                return ch
        name = Gdk.keyval_name(keyval) or ""
        if name in mapping:
            return mapping[name]
        low = name.lower()
        if low in KEY_USAGES:
            return low
        if name == "space":
            return "space"
        return None

    def _typing_in_field(self):
        focus = self.get_focus()
        return isinstance(focus, (Gtk.Entry, Gtk.TextView, Gtk.SpinButton))

    def _on_record_key_press(self, _ctl, keyval, keycode, state):
        if not self._rec_active or self._typing_in_field():
            return False
        name = self._key_name_from_keyval(keyval)
        if not name:
            return False
        self._append_record_event({"type": "key-down", "code": name})
        return True

    def _on_record_key_release(self, _ctl, keyval, keycode, state):
        if not self._rec_active or self._typing_in_field():
            return False
        name = self._key_name_from_keyval(keyval)
        if not name:
            return False
        self._append_record_event({"type": "key-up", "code": name})
        return True

    def _toggle_macro_record(self):
        if self._rec_active:
            self._rec_active = False
            self.macro_rec_btn.set_label("Start Recording")
            self.controller.save()
            self._render_macro_editor()
            return
        if not self._macro_cur():
            self._macro_new(False)
        self._rec_active = True
        self._rec_last = GLib.get_monotonic_time() / 1000.0
        self.macro_rec_btn.set_label("Stop Recording")
        self.macro_msg.set_text("Recording keyboard input while this window is focused…")
        self._render_macro_editor()

    def _macro_upload(self):
        if not self.macros:
            self.toast("Add at least one macro first")
            return
        import macro as macro_mod
        self.controller.save()
        spec = {"macros": copy.deepcopy(self.macros)}

        def work():
            image, packets, _ = macro_mod.build_macro_image(spec)
            with self.controller.device() as d:
                ok = d.upload_macro(image, packets)
            if not ok:
                raise RuntimeError("macro upload failed")
            return packets

        def done(packets):
            self.controller.save()
            self.macro_msg.set_text("Uploaded (%d packets)." % packets)
            self.toast("Macro image uploaded")

        def err(error):
            self.macro_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Uploading macros…", on_err=err)

    def _macro_bind(self):
        m = self._macro_cur()
        if not m:
            self.toast("Select a macro first")
            return

        def done(token):
            low = token.strip().lower()
            key = next((k for k in self.layout["keys"]
                        if low in (k["label"].lower(), k["name"].lower(), k["desc"].lower())), None)
            if not key:
                self.toast("Unknown key: %s" % token)
                return
            entry = action_macro(m.get("slot", 0), 1, clamp(int(m.get("repeat", 1)), 1, 255))
            table = self.state["keymap"]["base"]
            old = copy.deepcopy(table[key["index"]])
            table[key["index"]] = entry
            live = {i: e for i, e in enumerate(table) if e != [0, 0, 0, 0]}

            def work():
                with self.controller.device() as d:
                    return d.set_keymap("base", live)

            def finish(ok):
                if ok:
                    self._sync_profile_snapshot()
                    self.state["profiles"] = self.profiles
                    self.controller.save()
                    self._update_config_badges()
                    self.toast("Bound to %s (Top Layer)" % key["label"])
                else:
                    table[key["index"]] = old
                    self._update_config_badges()
                    self.toast("keymap upload failed")

            def err(error):
                table[key["index"]] = old
                self._update_config_badges()
                self.toast(str(error))

            self.run_async(work, finish, "Binding macro…", on_err=err)

        prompt_text(self, "Bind macro", "", done, placeholder="Key label/name, e.g. F5")

    # ------------------------------------------------------------- lighting
    def _build_lighting(self):
        page = self._page("Lighting Mode")
        split = Gtk.Box(spacing=18)
        split.set_vexpand(True)
        page.append(split)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_size_request(238, -1)
        left.append(label("Lighting Mode", dim=False))
        self.light_effect_order = [e for e in EFFECTS if e[0] != 0] + [e for e in EFFECTS if e[0] == 0]
        self.light_effect_list, sw = self._listbox(self._light_effect_selected)
        left.append(sw)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        right.set_hexpand(True)
        self.light_board = Keyboard(self.layout)
        self.light_board.set_vexpand(True)
        right.append(self.light_board)

        ctrl = Gtk.Box(spacing=26)
        c1 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        c1.set_hexpand(True)
        row = Gtk.Box(spacing=8)
        row.append(label("Colour", dim=True))
        self.light_color_btn = Gtk.ColorDialogButton.new(Gtk.ColorDialog())
        self.light_color_btn.connect("notify::rgba", lambda *_: self._update_light_preview())
        row.append(self.light_color_btn)
        self.light_colorful = Gtk.Switch()
        self.light_colorful.connect("notify::active", lambda *_: self._update_light_preview())
        row.append(label("Colorful", dim=True))
        row.append(self.light_colorful)
        c1.append(row)

        r1 = Gtk.Box(spacing=10)
        r1.append(label("Brightness", dim=True))
        self.light_bright = scale(0, 5, 1, 5)
        r1.append(self.light_bright)
        c1.append(r1)
        r2 = Gtk.Box(spacing=10)
        r2.append(label("Speed", dim=True))
        self.light_speed = scale(0, 5, 1, 3)
        r2.append(self.light_speed)
        c1.append(r2)
        r3 = Gtk.Box(spacing=10)
        r3.append(label("Direction", dim=True))
        self.light_dir = Gtk.DropDown.new_from_strings(["Left", "Right"])
        r3.append(self.light_dir)
        r3.append(button("Apply", self.apply_lighting, suggested=True))
        c1.append(r3)
        self.light_msg = label("", dim=True)
        c1.append(self.light_msg)
        ctrl.append(c1)
        right.append(ctrl)
        split.append(right)

        light = self.state["light"]
        mode_to_idx = {e[0]: i for i, e in enumerate(self.light_effect_order)}
        idx = mode_to_idx.get(int(light.get("mode", 11)), 0)
        self._light_loading = True
        self._fill_listbox(self.light_effect_list,
                           [name for _, name in self.light_effect_order], idx)
        self._light_loading = False
        self.light_color_btn.set_rgba(rgba_of_rgb(parse_hex_color(light.get("color", "ffff00"))))
        self.light_colorful.set_active(bool(light.get("colorful", 0)))
        self.light_bright.set_value(clamp(int(light.get("brightness", 5)), 0, 5))
        self.light_speed.set_value(clamp(int(light.get("speed", 3)), 0, 5))
        self.light_dir.set_selected(1 if int(light.get("direction", 0)) else 0)
        self._update_light_preview()

    def _selected_light_effect(self):
        row = self.light_effect_list.get_selected_row()
        idx = row.get_index() if row is not None else 0
        return self.light_effect_order[clamp(idx, 0, len(self.light_effect_order) - 1)][0]

    def _light_effect_selected(self, _lb, row):
        if getattr(self, "_light_loading", False) or row is None:
            return
        self._update_light_preview()

    def _update_light_preview(self):
        rgb = rgb_of_rgba(self.light_color_btn.get_rgba())
        colorful = self.light_colorful.get_active()
        mode = self._selected_light_effect()
        colors = {}
        if mode != 0:
            for k in self.layout["keys"]:
                if colorful:
                    colors[k["index"]] = _hsv_rgb((k["index"] * 37) % 360, 0.72, 0.9)
                else:
                    colors[k["index"]] = tuple(int(c * 0.65 + base * 0.35)
                                               for c, base in zip(rgb, (188, 188, 224)))
        self.light_board.set_colors(colors)

    def apply_lighting(self):
        mode = self._selected_light_effect()
        rgb = rgb_of_rgba(self.light_color_btn.get_rgba())
        colorful = 1 if self.light_colorful.get_active() else 0
        bright = int(self.light_bright.get_value())
        speed = int(self.light_speed.get_value())
        direction = self.light_dir.get_selected()

        def work():
            with self.controller.device() as d:
                return d.set_lighting(mode, rgb, colorful, bright, speed, direction)

        def done(ok):
            if not ok:
                self.light_msg.set_text("lighting command failed")
                self.toast("lighting command failed")
                return
            self.state["light"] = {
                "mode": mode, "color": rgb_hex(rgb), "colorful": colorful,
                "brightness": bright, "speed": speed, "direction": direction,
            }
            self.controller.save()
            self.light_msg.set_text("Lighting applied.")
            self.toast("Lighting applied")

        def err(error):
            self.light_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Applying lighting…", on_err=err)

    # --------------------------------------------------------------- TFT
    def _build_tft(self):
        page = self._page("TFT Screen")
        try:
            self._pil()
        except RuntimeError as e:
            page.append(label(str(e), dim=True))
            return
        layout = Gtk.Box(spacing=16)
        layout.set_vexpand(True)
        page.append(layout)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        left.set_size_request(164, -1)
        left.append(label("LED screen preview:", dim=False))
        self.tft_preview = Gtk.Picture()
        self.tft_preview.set_size_request(160, 96)
        self.tft_preview.set_halign(Gtk.Align.CENTER)
        left.append(self.tft_preview)
        self.tft_count = Gtk.Label(label="Frames: 1")
        self.tft_count.add_css_class("heading")
        left.append(self.tft_count)
        left.append(button("+  New frame", self._tft_add_frame))
        fl = Gtk.Box(spacing=6)
        fl.append(button("Import", self._tft_import))
        fl.append(button("Delete", self._tft_delete_frame))
        left.append(fl)
        left.append(label("160×96 RGB565 · max 255 frames", dim=True))
        layout.append(left)

        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        center.set_hexpand(True)
        tabs = Gtk.Box(spacing=16)
        tabs.append(label("Image preview:", dim=False))
        self.tft_grid = Gtk.CheckButton(label="Grid")
        self.tft_grid.connect("toggled", lambda *_: self._tft_update_edit_view())
        tabs.append(self.tft_grid)
        self.tft_play_btn = button("Preview", self._tft_toggle_play, flat=True)
        tabs.append(self.tft_play_btn)
        self.tft_size_label = label("1/1 · 160×96", dim=True)
        tabs.append(self.tft_size_label)
        center.append(tabs)

        self.tft_canvas = Gtk.Picture()
        self.tft_canvas.set_size_request(480, 288)
        self.tft_canvas.set_halign(Gtk.Align.CENTER)
        click = Gtk.GestureClick()
        click.connect("pressed", self._tft_pressed)
        self.tft_canvas.add_controller(click)
        drag = Gtk.GestureDrag()
        drag.connect("drag-update", self._tft_drag_update)
        drag.connect("drag-end", self._tft_drag_end)
        self.tft_canvas.add_controller(drag)
        center.append(self.tft_canvas)

        tools = Gtk.Box(spacing=8)
        self.tft_tool = Gtk.DropDown.new_from_strings(["Brush", "Eraser", "Fill", "Text"])
        tools.append(self.tft_tool)
        self.tft_text_entry = Gtk.Entry()
        self.tft_text_entry.set_placeholder_text("Text input…")
        self.tft_text_entry.set_size_request(130, -1)
        tools.append(self.tft_text_entry)
        self.tft_fontsize = Gtk.SpinButton.new_with_range(6, 48, 1)
        self.tft_fontsize.set_value(16)
        tools.append(label("Font", dim=True))
        tools.append(self.tft_fontsize)
        self.tft_brush = Gtk.SpinButton.new_with_range(1, 12, 1)
        self.tft_brush.set_value(2)
        tools.append(label("Brush", dim=True))
        tools.append(self.tft_brush)
        tools.append(button("Clear", self._tft_clear))
        tools.append(button("Copy", self._tft_copy_frame))
        tools.append(button("↶", self._tft_undo, flat=True))
        tools.append(button("↷", self._tft_redo, flat=True))
        center.append(tools)

        strip_scroll = Gtk.ScrolledWindow()
        strip_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        strip_scroll.set_min_content_height(92)
        self.tft_strip = Gtk.Box(spacing=8)
        strip_scroll.set_child(self.tft_strip)
        center.append(strip_scroll)

        bottom = Gtk.Box(spacing=10)
        bottom.append(label("Frame delay", dim=True))
        self.tft_delay = Gtk.SpinButton.new_with_range(10, 65535, 10)
        self.tft_delay.set_value(100)
        self.tft_delay.connect("value-changed", self._tft_delay_changed)
        bottom.append(self.tft_delay)
        bottom.append(label("ms", dim=True))
        self.tft_msg = label("", dim=True)
        self.tft_msg.set_hexpand(True)
        bottom.append(self.tft_msg)
        center.append(bottom)
        layout.append(center)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        right.set_size_request(220, -1)
        right.append(label("Color settings:", dim=False))
        self.tft_color_btn = Gtk.ColorDialogButton.new(Gtk.ColorDialog())
        self.tft_color_btn.set_rgba(rgba_of_rgb((255, 127, 0)))
        right.append(self.tft_color_btn)
        swrow = Gtk.Box(spacing=4)
        for sw in SWATCH_COLORS:
            b = Gtk.Button()
            b.set_size_request(24, 24)
            b.add_css_class("flat")
            b.set_tooltip_text("#" + sw)
            b.connect("clicked", lambda _b, c=sw: self.tft_color_btn.set_rgba(rgba_of_rgb(parse_hex_color(c))))
            swrow.append(b)
        right.append(swrow)
        right.append(button("Time Sync", self._tft_time_sync))
        right.append(button("Save Project", self._tft_save_project))
        right.append(button("Export GIF", self._tft_export_gif))
        right.append(button("Upload to keyboard", self._tft_upload, suggested=True))
        right.append(label("Frame editor supports brush, eraser, fill and text. "
                           "GIF export/import needs Pillow.", dim=True))
        layout.append(right)

        self.tft_frames = []
        self.tft_delays = []
        self.tft_cur = 0
        self.tft_undo = []
        self.tft_redo = []
        self._tft_dragging = None
        self._tft_blank()
        self._tft_render_all()

    def _pil(self):
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError as e:
            raise RuntimeError("Pillow is required for TFT editing/import/export") from e
        return Image, ImageDraw, ImageFont

    def _tft_blank(self):
        Image, _Draw, _Font = self._pil()
        self.tft_frames = [Image.new("RGB", (160, 96), (0, 0, 0))]
        self.tft_delays = [100]
        self.tft_cur = 0
        self.tft_undo = []
        self.tft_redo = []

    def _image_to_texture(self, img):
        bio = io.BytesIO()
        img.save(bio, format="PNG")
        return Gdk.Texture.new_from_bytes(GLib.Bytes.new(bio.getvalue()))

    def _tft_ensure(self):
        if not self.tft_frames:
            self._tft_blank()
        self.tft_cur = clamp(self.tft_cur, 0, len(self.tft_frames) - 1)

    def _tft_apply_grid(self, img):
        if not self.tft_grid.get_active():
            return img
        out = img.copy()
        px = out.load()
        for x in range(0, 160, 16):
            for y in range(96):
                px[x, y] = (255, 255, 255)
        for y in range(0, 96, 12):
            for x in range(160):
                px[x, y] = (255, 255, 255)
        return out

    def _tft_update_edit_view(self):
        self._tft_ensure()
        img = self._tft_apply_grid(self.tft_frames[self.tft_cur])
        self.tft_canvas.set_paintable(self._image_to_texture(img))

    def _tft_update_preview(self):
        self._tft_ensure()
        self.tft_preview.set_paintable(self._image_to_texture(self.tft_frames[self.tft_cur]))
        self.tft_count.set_text("Frames: %d" % len(self.tft_frames))
        self.tft_size_label.set_text("%d/%d · 160×96" % (self.tft_cur + 1, len(self.tft_frames)))

    def _tft_rebuild_strip(self):
        while True:
            child = self.tft_strip.get_first_child()
            if child is None:
                break
            self.tft_strip.remove(child)
        for i, frame in enumerate(self.tft_frames):
            b = Gtk.Button()
            b.add_css_class("flat")
            vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            pic = Gtk.Picture()
            pic.set_size_request(78, 47)
            pic.set_paintable(self._image_to_texture(frame))
            vb.append(pic)
            lbl = Gtk.Label(label=str(i + 1))
            vb.append(lbl)
            b.set_child(vb)
            if i == self.tft_cur:
                b.add_css_class("suggested-action")
            b.connect("clicked", lambda _b, idx=i: self._tft_select_frame(idx))
            self.tft_strip.append(b)

    def _tft_render_all(self):
        self._tft_ensure()
        self._tft_update_edit_view()
        self._tft_update_preview()
        self._tft_rebuild_strip()
        self._tft_loading = True
        self.tft_delay.set_value(clamp(int(self.tft_delays[self.tft_cur]), 10, 65535))
        self._tft_loading = False

    def _tft_select_frame(self, idx):
        self._tft_stop_play()
        self.tft_cur = clamp(idx, 0, len(self.tft_frames) - 1)
        self._tft_render_all()

    def _tft_push_undo(self):
        self.tft_undo.append(self.tft_frames[self.tft_cur].copy())
        if len(self.tft_undo) > 30:
            self.tft_undo.pop(0)
        self.tft_redo = []

    def _tft_point(self, x, y):
        w = max(1, self.tft_canvas.get_width())
        h = max(1, self.tft_canvas.get_height())
        return (clamp(int(x / w * 160), 0, 159), clamp(int(y / h * 96), 0, 95))

    def _tft_color(self):
        return rgb_of_rgba(self.tft_color_btn.get_rgba())

    def _tft_draw_line(self, x0, y0, x1, y1):
        Image, ImageDraw, _Font = self._pil()
        img = self.tft_frames[self.tft_cur]
        draw = ImageDraw.Draw(img)
        tool = self.tft_tool.get_selected()
        if tool == 1:
            color = (0, 0, 0)
        else:
            color = self._tft_color()
        width = clamp(int(self.tft_brush.get_value()), 1, 12)
        draw.line((x0, y0, x1, y1), fill=color, width=width)
        r = max(0, width // 2)
        draw.ellipse((x1 - r, y1 - r, x1 + r, y1 + r), fill=color)
        self._tft_update_edit_view()
        self._tft_update_preview()

    def _tft_pressed(self, gesture, n_press, x, y):
        if gesture.get_current_button() != 1:
            return
        if self._tft_playing:
            self._tft_stop_play()
        px, py = self._tft_point(x, y)
        tool = self.tft_tool.get_selected()
        if tool == 2 or tool == 3:
            self._tft_push_undo()
            if tool == 2:
                self._tft_flood_fill(px, py)
            else:
                text = self.tft_text_entry.get_text()
                if not text:
                    self.tft_msg.set_text("Enter text first.")
                    return
                Image, ImageDraw, ImageFont = self._pil()
                draw = ImageDraw.Draw(self.tft_frames[self.tft_cur])
                size = clamp(int(self.tft_fontsize.get_value()), 6, 48)
                try:
                    font = ImageFont.truetype("DejaVuSans.ttf", size)
                except OSError:
                    font = ImageFont.load_default()
                draw.text((px, py), text, fill=self._tft_color(), font=font)
                self._tft_update_edit_view()
                self._tft_update_preview()
            self._tft_rebuild_strip()
            self._tft_dragging = None
            return
        self._tft_push_undo()
        self._tft_dragging = (px, py)
        self._tft_draw_line(px, py, px, py)

    def _tft_drag_update(self, gesture, ox, oy):
        if not self._tft_dragging:
            return
        start = getattr(self, "_tft_drag_origin", None)
        if start is None:
            start = self._tft_dragging
            self._tft_drag_origin = start
        # current pointer position in canvas space comes from gesture point
        ok, bx, by = gesture.get_point(glib=None)
        if not ok:
            return
        px, py = self._tft_point(bx, by)
        last = self._tft_dragging
        if (px, py) != last:
            self._tft_draw_line(last[0], last[1], px, py)
            self._tft_dragging = (px, py)

    def _tft_drag_end(self, gesture, ox, oy):
        if self._tft_dragging is not None:
            self._tft_dragging = None
            self._tft_drag_origin = None
            self._tft_rebuild_strip()

    def _tft_flood_fill(self, x, y):
        img = self.tft_frames[self.tft_cur]
        px = img.load()
        target = px[x, y]
        fill = self._tft_color()
        if target == fill:
            return
        stack = [(x, y)]
        seen = set()
        while stack:
            cx, cy = stack.pop()
            if (cx, cy) in seen or cx < 0 or cx >= 160 or cy < 0 or cy >= 96:
                continue
            seen.add((cx, cy))
            if px[cx, cy] != target:
                continue
            px[cx, cy] = fill
            stack.extend(((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)))
        self._tft_update_edit_view()
        self._tft_update_preview()

    def _tft_delay_changed(self, *_args):
        if getattr(self, "_tft_loading", False):
            return
        if self.tft_frames:
            self.tft_delays[self.tft_cur] = clamp(int(self.tft_delay.get_value()), 10, 65535)

    def _tft_add_frame(self):
        Image, _Draw, _Font = self._pil()
        self.tft_frames.insert(self.tft_cur + 1, Image.new("RGB", (160, 96), (0, 0, 0)))
        self.tft_delays.insert(self.tft_cur + 1, 100)
        self.tft_cur += 1
        self.tft_undo = []
        self.tft_redo = []
        self._tft_render_all()

    def _tft_copy_frame(self):
        self.tft_frames.insert(self.tft_cur + 1, self.tft_frames[self.tft_cur].copy())
        self.tft_delays.insert(self.tft_cur + 1, self.tft_delays[self.tft_cur])
        self.tft_cur += 1
        self._tft_render_all()

    def _tft_delete_frame(self):
        if len(self.tft_frames) <= 1:
            self.toast("At least one frame is required")
            return
        self._tft_stop_play()
        self.tft_frames.pop(self.tft_cur)
        self.tft_delays.pop(self.tft_cur)
        self.tft_cur = clamp(self.tft_cur, 0, len(self.tft_frames) - 1)
        self.tft_undo = []
        self.tft_redo = []
        self._tft_render_all()

    def _tft_clear(self):
        Image, _Draw, _Font = self._pil()
        self._tft_push_undo()
        self.tft_frames[self.tft_cur] = Image.new("RGB", (160, 96), (0, 0, 0))
        self._tft_render_all()

    def _tft_undo(self):
        if not self.tft_undo:
            return
        self.tft_redo.append(self.tft_frames[self.tft_cur].copy())
        self.tft_frames[self.tft_cur] = self.tft_undo.pop()
        self._tft_render_all()

    def _tft_redo(self):
        if not self.tft_redo:
            return
        self.tft_undo.append(self.tft_frames[self.tft_cur].copy())
        self.tft_frames[self.tft_cur] = self.tft_redo.pop()
        self._tft_render_all()

    def _tft_stop_play(self):
        if self._tft_timer:
            GLib.source_remove(self._tft_timer)
            self._tft_timer = None
        self._tft_playing = False
        if hasattr(self, "tft_play_btn"):
            self.tft_play_btn.set_label("Preview")

    def _tft_toggle_play(self):
        if self._tft_playing:
            self._tft_stop_play()
            self._tft_update_preview()
            return
        self._tft_playing = True
        self.tft_play_btn.set_label("Stop")
        idx = [self.tft_cur]

        def step():
            if not self._tft_playing:
                return False
            i = idx[0] % len(self.tft_frames)
            self.tft_preview.set_paintable(self._image_to_texture(self.tft_frames[i]))
            delay = clamp(int(self.tft_delays[i]), 20, 65535)
            idx[0] = i + 1
            self._tft_timer = GLib.timeout_add(delay, step)
            return False

        step()

    def _tft_loading_state(self, value):
        self._tft_loading = value

    def _tft_import(self):
        def load(path):
            try:
                if path.lower().endswith(".json"):
                    import base64
                    obj = json.loads(Path(path).read_text())
                    frames = [rgb565_bytes_to_image(base64.b64decode(f), 160, 96)
                              for f in obj.get("frames", [])]
                    if not frames:
                        raise ValueError("project has no frames")
                    delays = [clamp(int(d), 10, 65535) for d in obj.get("delays", [])]
                    while len(delays) < len(frames):
                        delays.append(100)
                else:
                    scr = self.layout["screen"]
                    raw, delays = screen_frames_from_file(
                        path, scr["width"], scr["height"], fit="stretch",
                        max_frames=scr["maxframes"])
                    frames = [rgb565_bytes_to_image(fr, 160, 96) for fr in raw]
                self._tft_stop_play()
                self.tft_frames = frames
                self.tft_delays = delays
                self.tft_cur = 0
                self.tft_undo = []
                self.tft_redo = []
                self._tft_render_all()
                self.tft_msg.set_text("Imported %d frame(s)." % len(frames))
            except Exception as e:  # noqa: BLE001
                self.tft_msg.set_text(str(e))
                self.toast(str(e))

        choose_file(self, "Import image/GIF/project",
                    ["*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.json"], load)

    def _tft_save_project(self):
        import base64
        data = {
            "frames": [base64.b64encode(rgb565_bytes(img)).decode() for img in self.tft_frames],
            "delays": list(self.tft_delays),
        }

        def writer(path):
            path.write_text(json.dumps(data))

        save_file(self, "Save project", "ak870-screen.json", writer,
                  lambda ok, info: self.tft_msg.set_text(
                      "Project saved." if ok else "Save failed: %s" % info))

    def _tft_export_gif(self):
        frames = [rgb565_bytes(img) for img in self.tft_frames]
        delays = list(self.tft_delays)

        def writer(path):
            gif = screen_frames_to_gif(frames, delays, 160, 96)
            path.write_bytes(gif)

        save_file(self, "Export GIF", "ak870-screen.gif", writer,
                  lambda ok, info: self.tft_msg.set_text(
                      "GIF exported." if ok else "Export failed: %s" % info))

    def _tft_time_sync(self):
        def work():
            with self.controller.device() as d:
                return d.set_clock(1)

        def done(ok):
            self.tft_msg.set_text("Clock synced." if ok else "clock sync failed")
            self.toast("Clock synced" if ok else "clock sync failed")

        self.run_async(work, done, "Syncing clock…")

    def _tft_upload(self):
        scr = self.layout["screen"]
        raw_frames = [rgb565_bytes(img) for img in self.tft_frames]
        delays = list(self.tft_delays)
        try:
            buf, chunks, count, _delays = screen_buffer_from_frames(
                raw_frames, delays, scr["width"], scr["height"], scr["head"], scr["maxframes"])
        except Exception as e:  # noqa: BLE001
            self.tft_msg.set_text(str(e))
            self.toast(str(e))
            return

        def work():
            with self.controller.device() as d:
                return d.upload_screen(buf, chunks, slot=1)

        def done(ok):
            if ok:
                self.state["screen"] = {"slot": 1, "fit": "custom", "delay": delays[0] if delays else 100}
                self.controller.save()
                self.tft_msg.set_text("Uploaded %d frame(s) (%d chunks)." % (count, chunks))
                self.toast("LCD uploaded slot 1")
            else:
                self.tft_msg.set_text("screen upload failed")
                self.toast("screen upload failed")

        def err(error):
            self.tft_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Uploading LCD…", on_err=err)

    # -------------------------------------------------------- user lighting
    def _build_userlight(self):
        page = self._page("User Lighting")
        self.user_lights = self.state.get("user_lights") or [
            {"name": "Custom Light 1", "colors": {}, "brightness": 5}]
        self.ul_active = 0
        self.ul_colors = {}
        self.ul_selected = set()
        self._ul_loading = False

        split = Gtk.Box(spacing=18)
        split.set_vexpand(True)
        page.append(split)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_size_request(238, -1)
        left.append(self._tool_row(
            button("+", lambda: self._ul_toolbar("new")),
            button("⧉", lambda: self._ul_toolbar("copy")),
            button("✎", lambda: self._ul_toolbar("rename")),
            button("✕", lambda: self._ul_toolbar("delete")),
            button("⇩", lambda: self._ul_toolbar("import")),
            button("⇧", lambda: self._ul_toolbar("export")),
        ))
        self.ul_list, sw = self._listbox(self._ul_selected)
        left.append(sw)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_hexpand(True)
        checks = Gtk.Box(spacing=28, halign=Gtk.Align.CENTER)
        self.ul_sel_all = Gtk.CheckButton(label="Select All")
        self.ul_sel_num = Gtk.CheckButton(label="Numeric")
        self.ul_sel_wasd = Gtk.CheckButton(label="WASD")
        self.ul_sel_all.connect("toggled", lambda *_: self._ul_group_toggle("all"))
        self.ul_sel_num.connect("toggled", lambda *_: self._ul_group_toggle("num"))
        self.ul_sel_wasd.connect("toggled", lambda *_: self._ul_group_toggle("wasd"))
        checks.append(self.ul_sel_all)
        checks.append(self.ul_sel_num)
        checks.append(self.ul_sel_wasd)
        right.append(checks)

        self.ul_board = Keyboard(self.layout, paint_mode=True,
                                 on_paint=self._ul_paint, on_paint_end=self._ul_paint_end)
        self.ul_board.set_vexpand(True)
        right.append(self.ul_board)

        controls = Gtk.Box(spacing=20)
        self.ul_color_btn = Gtk.ColorDialogButton.new(Gtk.ColorDialog())
        self.ul_color_btn.set_rgba(rgba_of_rgb((255, 0, 0)))
        controls.append(label("Palette", dim=True))
        controls.append(self.ul_color_btn)
        controls.append(button("Fill Selected", self._ul_fill, suggested=True))
        controls.append(button("Clear", self._ul_clear))
        controls.append(button("Read", self._ul_read))
        controls.append(button("Upload", self._ul_upload, suggested=True))
        controls.append(label("Brightness", dim=True))
        self.ul_bright = scale(0, 5, 1, 5)
        controls.append(self.ul_bright)
        right.append(controls)
        self.ul_msg = label("Click or drag keys to paint them with the current colour. "
                            "Use Select All, Numeric or WASD then Fill Selected.", dim=True)
        right.append(self.ul_msg)
        split.append(right)

        self._ul_load(0)

    def _ul_colors_from_scheme(self, scheme):
        out = {}
        for k, v in (scheme.get("colors") or {}).items():
            try:
                idx = int(k)
                rgb = parse_hex_color(v) if isinstance(v, str) else tuple(int(x) for x in v)
                if 0 <= idx <= 143 and len(rgb) == 3:
                    out[idx] = tuple(clamp(int(c), 0, 255) for c in rgb)
            except (TypeError, ValueError):
                continue
        return out

    def _ul_store_current(self, save=False):
        if not (0 <= self.ul_active < len(self.user_lights)):
            return
        s = self.user_lights[self.ul_active]
        s["colors"] = {str(k): list(v) for k, v in self.ul_colors.items()}
        s["brightness"] = int(self.ul_bright.get_value())
        self.state["user_lights"] = self.user_lights
        if save:
            self.controller.save()

    def _ul_fill_list(self, select=None):
        idx = self.ul_active if select is None else select
        self._ul_loading = True
        self._fill_listbox(self.ul_list, [s.get("name", "Custom Light") for s in self.user_lights],
                           idx)
        self._ul_loading = False

    def _ul_selected(self, _lb, row):
        if self._ul_loading or row is None:
            return
        idx = row.get_index()
        if idx != self.ul_active:
            self._ul_store_current(save=True)
            self._ul_load(idx)

    def _ul_load(self, idx):
        self.ul_active = clamp(idx, 0, len(self.user_lights) - 1)
        scheme = self.user_lights[self.ul_active]
        self.ul_colors = self._ul_colors_from_scheme(scheme)
        self.ul_selected = set()
        self._ul_fill_list()
        self.ul_board.set_colors(self.ul_colors)
        self.ul_board.set_highlight(self.ul_selected)
        self.ul_bright.set_value(clamp(int(scheme.get("brightness", 5)), 0, 5))
        self._ul_sync_checks()

    def _ul_sync_checks(self):
        self._ul_loading = True
        for name, cb in (("all", self.ul_sel_all), ("num", self.ul_sel_num),
                         ("wasd", self.ul_sel_wasd)):
            keys = self._ul_group_keys(name)
            cb.set_active(bool(keys) and all(k in self.ul_selected for k in keys))
        self._ul_loading = False

    def _ul_group_keys(self, name):
        if name == "all":
            return [k["index"] for k in self.layout["keys"]]
        if name == "num":
            return [k["index"] for k in self.layout["keys"]
                    if len(k["label"]) == 1 and k["label"].isdigit()]
        want = {"W", "A", "S", "D"}
        return [k["index"] for k in self.layout["keys"]
                if k["label"].upper() in want]

    def _ul_group_toggle(self, name):
        if self._ul_loading:
            return
        cb = {"all": self.ul_sel_all, "num": self.ul_sel_num, "wasd": self.ul_sel_wasd}[name]
        keys = self._ul_group_keys(name)
        if cb.get_active():
            self.ul_selected.update(keys)
        else:
            self.ul_selected.difference_update(keys)
        self.ul_board.set_highlight(self.ul_selected)

    def _ul_paint(self, idx):
        if idx in self.ul_selected:
            # painting an already highlighted group member paints all highlighted keys
            for i in self.ul_selected:
                self.ul_colors[i] = rgb_of_rgba(self.ul_color_btn.get_rgba())
        else:
            self.ul_colors[idx] = rgb_of_rgba(self.ul_color_btn.get_rgba())
        self.ul_board.set_colors(self.ul_colors)

    def _ul_paint_end(self):
        self._ul_store_current(save=True)

    def _ul_fill(self):
        rgb = rgb_of_rgba(self.ul_color_btn.get_rgba())
        if not self.ul_selected:
            self.toast("Select keys first")
            return
        for idx in self.ul_selected:
            self.ul_colors[idx] = rgb
        self.ul_board.set_colors(self.ul_colors)
        self._ul_store_current(save=True)

    def _ul_clear(self):
        self.ul_colors = {}
        self.ul_selected = set()
        self.ul_board.set_colors(self.ul_colors)
        self.ul_board.set_highlight(self.ul_selected)
        self._ul_sync_checks()
        self._ul_store_current(save=True)

    def _ul_read(self):
        def work():
            with self.controller.device() as d:
                return d.read_perkey()

        def done(colors):
            if colors is None:
                self.toast("could not read per-key colours")
                return
            self.ul_colors = dict(colors)
            self.ul_board.set_colors(self.ul_colors)
            self._ul_store_current(save=True)
            self.ul_msg.set_text("Read %d keys." % len(colors))

        def err(error):
            self.ul_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Reading per-key colours…", on_err=err)

    def _ul_upload(self):
        self._ul_store_current(save=True)
        colors = dict(self.ul_colors)
        bright = int(self.ul_bright.get_value())

        def work():
            with self.controller.device() as d:
                return d.set_perkey(colors, bright)

        def done(ok):
            if ok:
                self.controller.save()
                self.ul_msg.set_text("Uploaded %d key colour(s)." % len(colors))
                self.toast("Per-key colours uploaded")
            else:
                self.ul_msg.set_text("per-key upload failed")
                self.toast("per-key upload failed")

        def err(error):
            self.ul_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Uploading per-key colours…", on_err=err)

    def _ul_toolbar(self, action):
        if action in ("new", "copy"):
            self._ul_store_current(save=True)
            old = self.user_lights[self.ul_active]
            n = len(self.user_lights) + 1
            if action == "copy":
                scheme = {"name": (old.get("name", "Custom Light") + " Copy")[:64],
                          "colors": copy.deepcopy(old.get("colors") or {}),
                          "brightness": old.get("brightness", 5)}
            else:
                scheme = {"name": "Custom Light %d" % n, "colors": {}, "brightness": 5}
            self.user_lights.append(scheme)
            self.state["user_lights"] = self.user_lights
            self.controller.save()
            self._ul_load(len(self.user_lights) - 1)
        elif action == "rename":
            cur = self.user_lights[self.ul_active]
            prompt_text(self, "Rename lighting", cur.get("name", ""),
                        lambda name: self._ul_rename(name))
        elif action == "delete":
            if len(self.user_lights) <= 1:
                self.toast("At least one lighting scheme is required")
                return
            cur = self.user_lights[self.ul_active]

            def do_delete():
                idx = self.ul_active
                self.user_lights.pop(idx)
                self.state["user_lights"] = self.user_lights
                self.controller.save()
                self._ul_load(clamp(idx, 0, len(self.user_lights) - 1))
                self.toast("Lighting deleted")

            confirm(self, "Delete lighting", 'Delete "%s"?' % cur.get("name", ""),
                    do_delete, ok_label="Delete")
        elif action == "export":
            self._ul_store_current()
            cur = self.user_lights[self.ul_active]
            data = {"name": cur.get("name", "Lighting"),
                    "colors": copy.deepcopy(cur.get("colors") or {})}
            save_file(self, "Export lighting", "ak870-light.json",
                      lambda path: path.write_text(json.dumps(data, indent=1)),
                      lambda ok, info: self.toast("Lighting exported" if ok else "Export failed: %s" % info))
        elif action == "import":
            def load(path):
                try:
                    obj = json.loads(Path(path).read_text())
                    scheme = {"name": str(obj.get("name") or "Imported Light")[:64],
                              "colors": obj.get("colors") or {}, "brightness": 5}
                    self._ul_store_current(save=True)
                    self.user_lights.append(scheme)
                    self.state["user_lights"] = self.user_lights
                    self.controller.save()
                    self._ul_load(len(self.user_lights) - 1)
                    self.toast("Lighting imported")
                except Exception as e:  # noqa: BLE001
                    self.toast("Import failed: %s" % e)

            choose_file(self, "Import lighting", ["*.json"], load)

    def _ul_rename(self, name):
        cur = self.user_lights[self.ul_active]
        cur["name"] = name[:64]
        self.state["user_lights"] = self.user_lights
        self.controller.save()
        self._ul_fill_list(select=self.ul_active)
        self.toast("Renamed")

    # -------------------------------------------------------- real-time light
    def _build_realtime(self):
        page = self._page("Real-time Lighting")
        self.realtime = self.state.get("realtime") or [
            {"name": "Real-time Lighting 1", "mode": 0, "color": "ff0000",
             "colors": {}, "brightness": 5}]
        self.rt_active = 0
        self.rt_mode = 0
        self.rt_colors = {}
        self.rt_selected = set()
        self._rt_loading = False

        split = Gtk.Box(spacing=18)
        split.set_vexpand(True)
        page.append(split)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_size_request(238, -1)
        left.append(self._tool_row(
            button("+", lambda: self._rt_toolbar("new")),
            button("⧉", lambda: self._rt_toolbar("copy")),
            button("✎", lambda: self._rt_toolbar("rename")),
            button("✕", lambda: self._rt_toolbar("delete")),
        ))
        self.rt_list, sw = self._listbox(self._rt_selected)
        sw.set_min_content_height(110)
        left.append(sw)
        left.append(label("Lighting Mode", dim=False))
        self.rt_modes, msw = self._listbox(self._rt_mode_selected)
        left.append(msw)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_hexpand(True)
        checks = Gtk.Box(spacing=28, halign=Gtk.Align.CENTER)
        self.rt_sel_all = Gtk.CheckButton(label="Select All")
        self.rt_sel_num = Gtk.CheckButton(label="Numeric")
        self.rt_sel_wasd = Gtk.CheckButton(label="WASD")
        self.rt_sel_all.connect("toggled", lambda *_: self._rt_group_toggle("all"))
        self.rt_sel_num.connect("toggled", lambda *_: self._rt_group_toggle("num"))
        self.rt_sel_wasd.connect("toggled", lambda *_: self._rt_group_toggle("wasd"))
        checks.append(self.rt_sel_all)
        checks.append(self.rt_sel_num)
        checks.append(self.rt_sel_wasd)
        right.append(checks)

        self.rt_board = Keyboard(self.layout, paint_mode=True,
                                 on_paint=self._rt_paint, on_paint_end=self._rt_paint_end)
        self.rt_board.set_vexpand(True)
        right.append(self.rt_board)
        controls = Gtk.Box(spacing=20)
        controls.append(label("Palette", dim=True))
        self.rt_color_btn = Gtk.ColorDialogButton.new(Gtk.ColorDialog())
        self.rt_color_btn.set_rgba(rgba_of_rgb((255, 0, 0)))
        controls.append(self.rt_color_btn)
        controls.append(button("Fill Selected", self._rt_fill))
        controls.append(button("Clear", self._rt_clear))
        controls.append(button("Apply", self._rt_apply, suggested=True))
        right.append(controls)
        self.rt_msg = label("Real-time modes are mapped onto the closest standard firmware "
                            "lighting effects. Per-key colours are sent when Static On is "
                            "selected with painted keys.", dim=True)
        right.append(self.rt_msg)
        split.append(right)

        self._fill_listbox(self.rt_modes, [name for name, _eff, _kind in REALTIME_MODES], 0)
        self._rt_fill_list()
        self._rt_load(0)

    def _rt_colors_from_scheme(self, scheme):
        out = {}
        for k, v in (scheme.get("colors") or {}).items():
            try:
                idx = int(k)
                rgb = parse_hex_color(v) if isinstance(v, str) else tuple(int(x) for x in v)
                if 0 <= idx <= 143 and len(rgb) == 3:
                    out[idx] = tuple(clamp(int(c), 0, 255) for c in rgb)
            except (TypeError, ValueError):
                continue
        return out

    def _rt_store_current(self, save=False):
        if not (0 <= self.rt_active < len(self.realtime)):
            return
        s = self.realtime[self.rt_active]
        s["mode"] = self.rt_mode
        s["color"] = rgb_hex(rgb_of_rgba(self.rt_color_btn.get_rgba()))
        s["colors"] = {str(k): list(v) for k, v in self.rt_colors.items()}
        self.state["realtime"] = self.realtime
        if save:
            self.controller.save()

    def _rt_fill_list(self, select=None):
        idx = self.rt_active if select is None else select
        self._rt_loading = True
        self._fill_listbox(self.rt_list, [s.get("name", "Real-time Lighting") for s in self.realtime],
                           idx)
        self._rt_loading = False

    def _rt_selected(self, _lb, row):
        if self._rt_loading or row is None:
            return
        idx = row.get_index()
        if idx != self.rt_active:
            self._rt_store_current(save=True)
            self._rt_load(idx)

    def _rt_mode_selected(self, _lb, row):
        if self._rt_loading or row is None:
            return
        self.rt_mode = clamp(row.get_index(), 0, len(REALTIME_MODES) - 1)
        self._rt_store_current(save=True)

    def _rt_load(self, idx):
        self.rt_active = clamp(idx, 0, len(self.realtime) - 1)
        scheme = self.realtime[self.rt_active]
        self.rt_mode = clamp(int(scheme.get("mode", 0)), 0, len(REALTIME_MODES) - 1)
        self.rt_colors = self._rt_colors_from_scheme(scheme)
        self.rt_selected = set()
        self._rt_loading = True
        self._rt_fill_list()
        if self.rt_modes.get_row_at_index(self.rt_mode):
            self.rt_modes.select_row(self.rt_modes.get_row_at_index(self.rt_mode))
        self._rt_loading = False
        self.rt_color_btn.set_rgba(rgba_of_rgb(parse_hex_color(scheme.get("color", "ff0000"))))
        self.rt_board.set_colors(self.rt_colors)
        self.rt_board.set_highlight(self.rt_selected)
        self._rt_sync_checks()

    def _rt_sync_checks(self):
        self._rt_loading = True
        for name, cb in (("all", self.rt_sel_all), ("num", self.rt_sel_num),
                         ("wasd", self.rt_sel_wasd)):
            keys = self._ul_group_keys(name)
            cb.set_active(bool(keys) and all(k in self.rt_selected for k in keys))
        self._rt_loading = False

    def _rt_group_toggle(self, name):
        if self._rt_loading:
            return
        cb = {"all": self.rt_sel_all, "num": self.rt_sel_num, "wasd": self.rt_sel_wasd}[name]
        keys = self._ul_group_keys(name)
        if cb.get_active():
            self.rt_selected.update(keys)
        else:
            self.rt_selected.difference_update(keys)
        self.rt_board.set_highlight(self.rt_selected)

    def _rt_paint(self, idx):
        rgb = rgb_of_rgba(self.rt_color_btn.get_rgba())
        if idx in self.rt_selected:
            for i in self.rt_selected:
                self.rt_colors[i] = rgb
        else:
            self.rt_colors[idx] = rgb
        self.rt_board.set_colors(self.rt_colors)

    def _rt_paint_end(self):
        self._rt_store_current(save=True)

    def _rt_fill(self):
        if not self.rt_selected:
            self.toast("Select keys first")
            return
        rgb = rgb_of_rgba(self.rt_color_btn.get_rgba())
        for idx in self.rt_selected:
            self.rt_colors[idx] = rgb
        self.rt_board.set_colors(self.rt_colors)
        self._rt_store_current(save=True)

    def _rt_clear(self):
        self.rt_colors = {}
        self.rt_selected = set()
        self.rt_board.set_colors(self.rt_colors)
        self.rt_board.set_highlight(self.rt_selected)
        self._rt_sync_checks()
        self._rt_store_current(save=True)

    def _rt_apply(self):
        self._rt_store_current(save=True)
        mode_name, effect, kind = REALTIME_MODES[self.rt_mode]
        rgb = rgb_of_rgba(self.rt_color_btn.get_rgba())
        colors = dict(self.rt_colors)

        def work():
            with self.controller.device() as d:
                if self.rt_mode == 0 and colors:
                    return d.set_perkey(colors, 5)
                return d.set_lighting(effect, rgb, 0, 5, 3, 0)

        def done(ok):
            if ok:
                self.controller.save()
                self.rt_msg.set_text("Applied %s." % mode_name)
                self.toast("Real-time lighting applied")
            else:
                self.rt_msg.set_text("lighting command failed")
                self.toast("lighting command failed")

        def err(error):
            self.rt_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Applying real-time lighting…", on_err=err)

    def _rt_toolbar(self, action):
        if action in ("new", "copy"):
            self._rt_store_current(save=True)
            old = self.realtime[self.rt_active]
            n = len(self.realtime) + 1
            if action == "copy":
                scheme = copy.deepcopy(old)
                scheme["name"] = (old.get("name", "Real-time Lighting") + " Copy")[:64]
            else:
                scheme = {"name": "Real-time Lighting %d" % n, "mode": 0,
                          "color": "ff0000", "colors": {}, "brightness": 5}
            self.realtime.append(scheme)
            self.state["realtime"] = self.realtime
            self.controller.save()
            self._rt_load(len(self.realtime) - 1)
        elif action == "rename":
            cur = self.realtime[self.rt_active]
            prompt_text(self, "Rename real-time preset", cur.get("name", ""),
                        lambda name: self._rt_rename(name))
        elif action == "delete":
            if len(self.realtime) <= 1:
                self.toast("At least one preset is required")
                return
            cur = self.realtime[self.rt_active]

            def do_delete():
                idx = self.rt_active
                self.realtime.pop(idx)
                self.state["realtime"] = self.realtime
                self.controller.save()
                self._rt_load(clamp(idx, 0, len(self.realtime) - 1))
                self.toast("Preset deleted")

            confirm(self, "Delete preset", 'Delete "%s"?' % cur.get("name", ""),
                    do_delete, ok_label="Delete")

    def _rt_rename(self, name):
        cur = self.realtime[self.rt_active]
        cur["name"] = name[:64]
        self.state["realtime"] = self.realtime
        self.controller.save()
        self._rt_fill_list(select=self.rt_active)
        self.toast("Renamed")

    # ----------------------------------------------------------- music rhythm
    def _build_music(self):
        page = self._page("Music Rhythm")
        self.music = self.state.get("music") or [
            {"name": "New Music Effect 1", "rhythm": "Rainbow", "amplitude": 50,
             "background": "Off", "background_brightness": 100}]
        self.mu_active = 0
        self._mu_loading = False

        split = Gtk.Box(spacing=18)
        split.set_vexpand(True)
        page.append(split)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_size_request(238, -1)
        left.append(self._tool_row(
            button("+", lambda: self._mu_toolbar("new")),
            button("⧉", lambda: self._mu_toolbar("copy")),
            button("✎", lambda: self._mu_toolbar("rename")),
            button("✕", lambda: self._mu_toolbar("delete")),
            button("⇩", lambda: self._mu_toolbar("import")),
            button("⇧", lambda: self._mu_toolbar("export")),
        ))
        self.mu_list, sw = self._listbox(self._mu_selected)
        left.append(sw)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        right.set_hexpand(True)
        self.mu_board = Keyboard(self.layout)
        self.mu_board.set_vexpand(True)
        right.append(self.mu_board)

        grid = Gtk.Grid(column_spacing=24, row_spacing=10)
        grid.attach(label("Rhythm", dim=False), 0, 0, 1, 1)
        self.mu_rhythm = Gtk.DropDown.new_from_strings(MUSIC_RHYTHMS)
        self.mu_rhythm.connect("notify::selected", lambda *_: self._mu_controls_changed())
        grid.attach(self.mu_rhythm, 1, 0, 1, 1)
        grid.attach(label("Amplitude", dim=False), 2, 0, 1, 1)
        self.mu_amp = scale(0, 100, 1, 50)
        self.mu_amp.connect("value-changed", lambda *_: self._mu_controls_changed())
        grid.attach(self.mu_amp, 3, 0, 1, 1)

        grid.attach(label("Background Mode", dim=False), 0, 1, 1, 1)
        self.mu_bg = Gtk.DropDown.new_from_strings(MUSIC_BACKGROUNDS)
        self.mu_bg.connect("notify::selected", lambda *_: self._mu_controls_changed())
        grid.attach(self.mu_bg, 1, 1, 1, 1)
        grid.attach(label("Background Brightness", dim=False), 2, 1, 1, 1)
        self.mu_bgb = scale(0, 100, 1, 100)
        self.mu_bgb.connect("value-changed", lambda *_: self._mu_controls_changed())
        grid.attach(self.mu_bgb, 3, 1, 1, 1)
        right.append(grid)

        row = Gtk.Box(spacing=10)
        row.append(button("Save", self._mu_save, suggested=True))
        row.append(button("Apply Fallback Lighting", self._mu_apply_fallback))
        self.mu_msg = label("", dim=True)
        self.mu_msg.set_hexpand(True)
        row.append(self.mu_msg)
        right.append(row)
        right.append(label("Audio-reactive Music Rhythm requires Windows audio capture and is "
                           "not available on Linux. Presets are stored locally; Apply Fallback "
                           "maps the chosen rhythm to a standard lighting effect without audio sync.",
                           dim=True))
        split.append(right)

        self._mu_fill_list()
        self._mu_load(0)

    def _mu_fill_list(self, select=None):
        idx = self.mu_active if select is None else select
        self._mu_loading = True
        self._fill_listbox(self.mu_list, [s.get("name", "Music Effect") for s in self.music], idx)
        self._mu_loading = False

    def _mu_selected(self, _lb, row):
        if self._mu_loading or row is None:
            return
        idx = row.get_index()
        if idx != self.mu_active:
            self._mu_store_current(save=True)
            self._mu_load(idx)

    def _mu_load(self, idx):
        self.mu_active = clamp(idx, 0, len(self.music) - 1)
        m = self.music[self.mu_active]
        self._mu_loading = True
        self.mu_rhythm.set_selected(MUSIC_RHYTHMS.index(m.get("rhythm", "Rainbow"))
                                    if m.get("rhythm", "Rainbow") in MUSIC_RHYTHMS else 0)
        self.mu_bg.set_selected(MUSIC_BACKGROUNDS.index(m.get("background", "Off"))
                                if m.get("background", "Off") in MUSIC_BACKGROUNDS else 0)
        self.mu_amp.set_value(clamp(int(m.get("amplitude", 50)), 0, 100))
        self.mu_bgb.set_value(clamp(int(m.get("background_brightness", 100)), 0, 100))
        self._mu_fill_list()
        self._mu_loading = False
        self._mu_update_preview()

    def _mu_store_current(self, save=False):
        if not (0 <= self.mu_active < len(self.music)):
            return
        m = self.music[self.mu_active]
        m["rhythm"] = MUSIC_RHYTHMS[clamp(self.mu_rhythm.get_selected(), 0, len(MUSIC_RHYTHMS) - 1)]
        m["background"] = MUSIC_BACKGROUNDS[clamp(self.mu_bg.get_selected(), 0,
                                                  len(MUSIC_BACKGROUNDS) - 1)]
        m["amplitude"] = int(self.mu_amp.get_value())
        m["background_brightness"] = int(self.mu_bgb.get_value())
        self.state["music"] = self.music
        if save:
            self.controller.save()

    def _mu_controls_changed(self):
        if self._mu_loading:
            return
        self._mu_store_current()
        self._mu_update_preview()

    def _mu_update_preview(self):
        rhythm = MUSIC_RHYTHMS[clamp(self.mu_rhythm.get_selected(), 0, len(MUSIC_RHYTHMS) - 1)]
        mode, color, colorful = MUSIC_RHYTHM_FALLBACK.get(rhythm, (6, "ffffff", 1))
        rgb = parse_hex_color(color)
        colors = {}
        if mode != 0:
            for k in self.layout["keys"]:
                if colorful:
                    colors[k["index"]] = _hsv_rgb((k["index"] * 37) % 360, 0.72, 0.9)
                else:
                    colors[k["index"]] = tuple(int(c * 0.7 + base * 0.3)
                                               for c, base in zip(rgb, (188, 188, 224)))
        self.mu_board.set_colors(colors)

    def _mu_save(self):
        self._mu_store_current(save=True)
        self.mu_msg.set_text("Music preset saved locally.")
        self.toast("Music preset saved")

    def _mu_apply_fallback(self):
        self._mu_store_current(save=True)
        m = self.music[self.mu_active]
        rhythm = m.get("rhythm", "Rainbow")
        mode, color, colorful = MUSIC_RHYTHM_FALLBACK.get(rhythm, (6, "ffffff", 1))
        rgb = parse_hex_color(color)
        bgb = int(m.get("background_brightness", 100))
        bright = clamp(round(bgb * 5 / 100), 1, 5) if bgb > 0 else 0
        speed = clamp(round(int(m.get("amplitude", 50)) / 20), 1, 5)

        def work():
            with self.controller.device() as d:
                return d.set_lighting(mode, rgb, colorful, bright, speed, 0)

        def done(ok):
            if ok:
                self.controller.save()
                self.mu_msg.set_text("Fallback lighting applied (no audio sync).")
                self.toast("Fallback lighting applied")
            else:
                self.mu_msg.set_text("lighting command failed")
                self.toast("lighting command failed")

        def err(error):
            self.mu_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Applying fallback lighting…", on_err=err)

    def _mu_toolbar(self, action):
        if action in ("new", "copy"):
            self._mu_store_current(save=True)
            old = self.music[self.mu_active]
            n = len(self.music) + 1
            if action == "copy":
                scheme = copy.deepcopy(old)
                scheme["name"] = (old.get("name", "Music Effect") + " Copy")[:64]
            else:
                scheme = {"name": "New Music Effect %d" % n, "rhythm": "Rainbow",
                          "amplitude": 50, "background": "Off", "background_brightness": 100}
            self.music.append(scheme)
            self.state["music"] = self.music
            self.controller.save()
            self._mu_load(len(self.music) - 1)
        elif action == "rename":
            cur = self.music[self.mu_active]

            def done(name):
                cur["name"] = name[:64]
                self.state["music"] = self.music
                self.controller.save()
                self._mu_fill_list(select=self.mu_active)
                self.toast("Renamed")

            prompt_text(self, "Rename music effect", cur.get("name", ""), done)
        elif action == "delete":
            if len(self.music) <= 1:
                self.toast("At least one effect is required")
                return
            cur = self.music[self.mu_active]

            def do_delete():
                idx = self.mu_active
                self.music.pop(idx)
                self.state["music"] = self.music
                self.controller.save()
                self._mu_load(clamp(idx, 0, len(self.music) - 1))
                self.toast("Effect deleted")

            confirm(self, "Delete effect", 'Delete "%s"?' % cur.get("name", ""),
                    do_delete, ok_label="Delete")
        elif action == "export":
            self._mu_store_current()
            cur = self.music[self.mu_active]
            save_file(self, "Export music effect", "ak870-music.json",
                      lambda path: path.write_text(json.dumps(cur, indent=1)),
                      lambda ok, info: self.toast("Music effect exported" if ok else
                                                  "Export failed: %s" % info))
        elif action == "import":
            def load(path):
                try:
                    obj = json.loads(Path(path).read_text())
                    self._mu_store_current(save=True)
                    scheme = {
                        "name": str(obj.get("name") or "Imported Music Effect")[:64],
                        "rhythm": str(obj.get("rhythm") or "Rainbow")
                        if str(obj.get("rhythm") or "Rainbow") in MUSIC_RHYTHMS else "Rainbow",
                        "amplitude": clamp(int(obj.get("amplitude", 50)), 0, 100),
                        "background": str(obj.get("background") or "Off")
                        if str(obj.get("background") or "Off") in MUSIC_BACKGROUNDS else "Off",
                        "background_brightness": clamp(int(obj.get("background_brightness", 100)), 0, 100),
                    }
                    self.music.append(scheme)
                    self.state["music"] = self.music
                    self.controller.save()
                    self._mu_load(len(self.music) - 1)
                    self.toast("Music effect imported")
                except Exception as e:  # noqa: BLE001
                    self.toast("Import failed: %s" % e)

            choose_file(self, "Import music effect", ["*.json"], load)

    # ------------------------------------------------------------- settings
    def _build_settings(self):
        page = self._page("System Settings")
        split = Gtk.Box(spacing=28)
        split.set_vexpand(True)
        page.append(split)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        left.set_size_request(320, -1)
        left.append(label("Language", dim=False))
        self.st_lang = Gtk.DropDown.new_from_strings(["English"])
        left.append(self.st_lang)

        self.st_autostart = Gtk.CheckButton(label="Automatic Start")
        left.append(self.st_autostart)

        left.append(label("Key Response Time", dim=False))
        left.append(label("Debounce levels: 1 Level (fastest) to 5 Level (most stable).", dim=True))
        self.st_debounce = Gtk.DropDown.new_from_strings(
            ["1 Level", "2 Level", "3 Level", "4 Level", "5 Level"])
        left.append(self.st_debounce)

        left.append(label("Sleep Time", dim=False))
        self.st_sleep = Gtk.DropDown.new_from_strings(
            ["No Sleep", "1 min", "5 min", "30 min"])
        left.append(self.st_sleep)

        self.st_fw = button("Firmware Update")
        self.st_fw.set_sensitive(False)
        self.st_fw.set_tooltip_text("Firmware flashing deliberately omitted: wrong image can brick keyboard")
        left.append(self.st_fw)

        self.st_reset = button("Reset Keyboard", self._settings_reset)
        left.append(self.st_reset)

        self.st_factory = button("Factory Reset")
        self.st_factory.set_sensitive(False)
        self.st_factory.set_tooltip_text("Factory reset deliberately omitted: clears all data/remaps")
        left.append(self.st_factory)
        split.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        right.set_hexpand(True)
        self.st_board = Keyboard(self.layout)
        self.st_board.set_vexpand(True)
        right.append(self.st_board)

        self.st_nowin = Gtk.CheckButton(label="Disable Windows Key")
        self.st_noaltf4 = Gtk.CheckButton(label="Disable ALT + F4")
        self.st_noalttab = Gtk.CheckButton(label="Disable ALT + TAB")
        for cb in (self.st_nowin, self.st_noaltf4, self.st_noalttab):
            right.append(cb)

        row = Gtk.Box(spacing=10)
        row.append(button("Apply", self._settings_apply, suggested=True))
        row.append(button("Sync Clock", self._settings_clock))
        self.st_msg = label("", dim=True)
        self.st_msg.set_hexpand(True)
        row.append(self.st_msg)
        right.append(row)
        right.append(label("Firmware Update and Factory Reset are omitted to avoid bricking / "
                           "clearing data. Reset Keyboard clears remapped keys only and leaves "
                           "lighting/macros untouched.", dim=True))
        split.append(right)

        self._load_settings()

    def _load_settings(self):
        kw = self.state.get("settings") or {}
        prefs = self.state.get("prefs") or {}
        self.st_autostart.set_active(bool(prefs.get("auto_start")))
        self.st_debounce.set_selected(clamp(int(kw.get("debounce", 1)) - 1, 0, 4))
        self.st_sleep.set_selected(clamp(int(kw.get("sleep", 0)), 0, 3))
        self.st_nowin.set_active(bool(kw.get("no_win")))
        self.st_noaltf4.set_active(bool(kw.get("no_altf4")))
        self.st_noalttab.set_active(bool(kw.get("no_alttab")))

    def _settings_kw(self):
        return {
            "no_alttab": 1 if self.st_noalttab.get_active() else 0,
            "no_altf4": 1 if self.st_noaltf4.get_active() else 0,
            "no_win": 1 if self.st_nowin.get_active() else 0,
            "fn_switch": 1 if (self.state.get("prefs") or {}).get("fn_mode") == "toggle" else 0,
            "sleep": clamp(self.st_sleep.get_selected(), 0, 3),
            "debounce": clamp(self.st_debounce.get_selected() + 1, 1, 5),
        }

    def _settings_apply(self):
        kw = self._settings_kw()
        prefs = self.state.setdefault("prefs", {})
        enabled = 1 if self.st_autostart.get_active() else 0
        prefs["auto_start"] = enabled
        try:
            write_autostart(enabled)
        except OSError as e:
            self.toast("Autostart failed: %s" % e)
        self.state["settings"] = kw
        self.controller.save()

        def work():
            with self.controller.device() as d:
                return d.set_settings(**kw)

        def done(ok):
            if ok:
                self._load_settings()
                self.st_msg.set_text("Settings applied.")
                self.toast("Settings applied")
            else:
                self.st_msg.set_text("settings command failed")
                self.toast("settings command failed")

        def err(error):
            self.st_msg.set_text("Saved locally; keyboard write failed: %s" % error)
            self.toast("Saved locally; keyboard write failed")

        self.run_async(work, done, "Applying settings…", on_err=err)

    def _settings_clock(self):
        def work():
            with self.controller.device() as d:
                return d.set_clock(1)

        def done(ok):
            self.st_msg.set_text("Clock synced." if ok else "clock sync failed")
            self.toast("Clock synced" if ok else "clock sync failed")

        def err(error):
            self.st_msg.set_text(str(error))
            self.toast(str(error))

        self.run_async(work, done, "Syncing clock…", on_err=err)

    def _settings_reset(self):
        def do_reset():
            def work():
                with self.controller.device() as d:
                    for layer in ("base", "fn"):
                        if not d.set_keymap(layer, {}):
                            raise RuntimeError("reset failed")
                return True

            def done(_ok):
                self.state["keymap"] = {"base": [[0, 0, 0, 0] for _ in range(144)],
                                        "fn": [[0, 0, 0, 0] for _ in range(144)]}
                self._sync_profile_snapshot()
                self.state["profiles"] = self.profiles
                self.controller.save()
                self._update_config_badges()
                self.st_msg.set_text("Keymaps reset.")
                self.toast("Keymaps reset")

            def err(error):
                self.st_msg.set_text(str(error))
                self.toast(str(error))

            self.run_async(work, done, "Resetting keymaps…", on_err=err)

        confirm(self, "Reset keyboard", "Clear all remapped keys on both Top and Fn layers?",
                do_reset, ok_label="Reset")


def _hsv_rgb(h, s, v):
    h = (h % 360) / 60.0
    i = int(h)
    f = h - i
    p = v * (1 - s)
    q = v * (1 - s * f)
    t = v * (1 - s * (1 - f))
    r, g, b = [(v, t, p), (q, v, p), (p, v, t), (p, q, v),
               (t, p, v), (v, p, q)][i % 6]
    return (round(r * 255), round(g * 255), round(b * 255))


class Ak870App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.controller = Controller()
        self.window = None

    def do_activate(self):
        if not self.window:
            self.window = Ak870Window(self, self.controller)
        self.window.present()


def run(argv=None):
    return Ak870App().run(list(sys.argv[:1]) if argv is None else argv)


if __name__ == "__main__":
    sys.exit(run())
