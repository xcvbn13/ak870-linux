#!/usr/bin/env python3
"""Native GTK4/libadwaita front-end for the AJAZZ AK870.

The protocol lives in ak870.py.  This file only builds the native UI, so the
CLI and the web UI keep working unchanged.

    python3 ak870_native.py
    ak870 native
"""
from __future__ import annotations

import os
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from ak870 import (  # noqa: E402
    EFFECTS,
    Controller,
    DeviceError,
    clamp,
    encode_action_text,
    load_layout,
    parse_hex_color,
    rgb_hex,
    screen_buffer,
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
    ("Raw hex", "raw"),
]

MEDIA = ["play", "stop", "previous", "next", "volup", "voldown", "mute"]
CONSUMER = ["mycomputer", "calculator", "mail", "homepage", "refresh", "back",
            "forward", "favorites", "search"]
MOUSE = ["left", "right", "middle", "back", "forward", "double"]
SHORTCUTS = ["win+d", "win+e", "win+l", "ctrl+w", "alt+tab", "ctrl+c", "ctrl+v", "ctrl+x"]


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


class Keyboard(Gtk.DrawingArea):
    """Draws the layout and maps pointer coordinates back to key indexes."""

    def __init__(self, layout, on_key=None, paint_mode=False, on_paint=None):
        super().__init__()
        self.keys = layout["keys"]
        self.on_key = on_key
        self.on_paint = on_paint
        self.paint_mode = paint_mode
        self.colors = {}
        self.selected = None
        self._drag_start = None

        xs = [k["rect"][0] for k in self.keys] + [k["rect"][0] + k["rect"][2] for k in self.keys]
        ys = [k["rect"][1] for k in self.keys] + [k["rect"][1] + k["rect"][3] for k in self.keys]
        self.bounds = (min(xs), min(ys), max(xs), max(ys))

        self.set_content_height(300)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

        click = Gtk.GestureClick()
        click.connect("pressed", self._pressed)
        self.add_controller(click)

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._drag_begin)
        drag.connect("drag-update", self._drag_update)
        self.add_controller(drag)

    def set_colors(self, colors):
        self.colors = dict(colors)
        self.queue_draw()

    def select(self, idx):
        self.selected = idx
        self.queue_draw()

    def _transform(self):
        w, h = self.get_width(), self.get_height()
        x0, y0, x1, y1 = self.bounds
        pad = 10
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
        if self.paint_mode and self.on_paint:
            idx = self.key_at(x, y)
            if idx is not None:
                self.on_paint(idx)

    def _drag_update(self, gesture, ox, oy):
        if not self.paint_mode or not self.on_paint or not self._drag_start:
            return
        idx = self.key_at(self._drag_start[0] + ox, self._drag_start[1] + oy)
        if idx is not None:
            self.on_paint(idx)

    def _draw(self, area, cr, width, height):
        cr.set_source_rgb(0.07, 0.08, 0.10)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        s, ox, oy = self._transform()
        font = max(7.0, min(12.0, 10.0 * s))
        for k in self.keys:
            rx, ry, rw, rh = k["rect"]
            x, y, w, h = ox + rx * s, oy + ry * s, rw * s, rh * s
            color = self.colors.get(k["index"])
            cr.rectangle(x, y, w, h)
            if color:
                cr.set_source_rgb(*(c / 255 for c in color))
            else:
                cr.set_source_rgb(0.135, 0.15, 0.19)
            cr.fill_preserve()
            cr.set_line_width(1.0)
            if k["index"] == self.selected:
                cr.set_source_rgb(1.0, 0.70, 0.0)
                cr.set_line_width(2.0)
            else:
                cr.set_source_rgb(0.20, 0.22, 0.27)
            cr.stroke()

            cr.set_source_rgb(0.85, 0.87, 0.90)
            cr.select_font_face("DejaVu Sans", 0, 0)
            cr.set_font_size(font)
            text = k["label"]
            ext = cr.text_extents(text)
            if ext.width <= w - 3:
                cr.move_to(x + (w - ext.width) / 2 - ext.x_bearing,
                           y + (h + ext.height) / 2 - ext.y_bearing)
                cr.show_text(text)


class Ak870Window(Adw.ApplicationWindow):
    def __init__(self, app, controller):
        super().__init__(application=app, title="AJAZZ AK870")
        self.controller = controller
        self.layout = controller.layout
        self.paint = {}
        self.busy = False
        self.screen_path = None

        self.set_default_size(1180, 820)
        self.set_icon_name("ajazz-ak870-keyboard-driver")
        self.connect("close-request", self._on_close)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(root)

        header = Adw.HeaderBar()
        self.status_label = Gtk.Label(label="")
        self.status_label.add_css_class("heading")
        self.status_label.set_margin_start(10)
        header.pack_start(self.status_label)

        self.battery_label = Gtk.Label(label="")
        self.battery_label.add_css_class("heading")
        self.battery_label.set_margin_start(10)
        self.battery_label.set_visible(False)
        header.pack_start(self.battery_label)

        refresh = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh.set_tooltip_text("Reconnect / refresh status")
        refresh.connect("clicked", lambda *_: self.refresh_status())
        header.pack_end(refresh)

        self.banner = Adw.Banner(title="Keyboard not found — connect it over USB")
        self.banner.set_revealed(False)

        self.view = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.view)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)
        root.append(header)
        root.append(self.banner)
        root.append(self.view)

        self._build_lighting()
        self._build_perkey()
        self._build_keymap()
        self._build_settings()
        self._build_screen()
        self.refresh_status()
        self.refresh_battery()
        GLib.timeout_add_seconds(60, self.refresh_battery)

    # ------------------------------------------------------------------ util
    def _on_close(self, *_args):
        self.get_application().quit()
        return False

    def toast(self, text):
        self.toast_overlay.add_toast(Adw.Toast(title=text))

    def run_async(self, fn, on_ok, busy_text):
        if self.busy:
            return
        self.busy = True
        self.status_label.set_text(busy_text)

        def worker():
            try:
                result = fn()
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._async_done, None, e, on_ok)
            else:
                GLib.idle_add(self._async_done, result, None, on_ok)

        threading.Thread(target=worker, daemon=True).start()

    def _async_done(self, result, error, on_ok):
        self.busy = False
        if error is not None:
            self.status_label.set_text("")
            self.toast(str(error))
            self.refresh_status()
        else:
            self.status_label.set_text("")
            if on_ok:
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
            self.status_label.set_text(st["name"] or "connected")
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

    def _page(self, title, icon):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(18)
        box.set_margin_end(18)
        self.view.add_titled(box, title.lower().replace(" ", "-"), title)
        return box

    def _header_row(self, title, subtitle):
        row = Adw.ActionRow()
        row.set_title(title)
        if subtitle:
            row.set_subtitle(subtitle)
        return row

    # -------------------------------------------------------------- lighting
    def _build_lighting(self):
        page = Adw.PreferencesPage()
        self.view.add_titled(page, "lighting", "Lighting")
        group = Adw.PreferencesGroup(title="Lighting")
        page.add(group)

        self.effect_row = Adw.ComboRow()
        self.effect_row.set_title("Effect")
        self.effect_row.set_model(Gtk.StringList.new([name for _, name in EFFECTS]))
        group.add(self.effect_row)

        self.color_btn = Gtk.ColorDialogButton.new(Gtk.ColorDialog())
        self.color_btn.set_rgba(rgba_of_rgb((255, 255, 0)))
        color_row = self._header_row("Colour", None)
        color_row.add_suffix(self.color_btn)
        group.add(color_row)

        self.bright_scale = scale(0, 5, 1, 5)
        bright_row = self._header_row("Brightness", "0–5")
        bright_row.add_suffix(self.bright_scale)
        group.add(bright_row)

        self.speed_scale = scale(0, 5, 1, 3)
        speed_row = self._header_row("Speed", "0–5")
        speed_row.add_suffix(self.speed_scale)
        group.add(speed_row)

        self.dir_scale = scale(0, 3, 1, 0)
        dir_row = self._header_row("Direction", "0–3")
        dir_row.add_suffix(self.dir_scale)
        group.add(dir_row)

        self.colorful_row = Adw.SwitchRow()
        self.colorful_row.set_title("Colourful")
        group.add(self.colorful_row)

        apply_btn = Gtk.Button(label="Apply lighting")
        apply_btn.add_css_class("suggested-action")
        apply_btn.add_css_class("pill")
        apply_btn.connect("clicked", lambda *_: self.apply_lighting())
        apply_row = self._header_row("Apply", "Send the lighting settings to the keyboard")
        apply_row.add_suffix(apply_btn)
        applied = Adw.PreferencesGroup()
        applied.add(apply_row)
        page.add(applied)

        light = self.controller.state["light"]
        names = [name for _, name in EFFECTS]
        mode_to_name = {mode: name for mode, name in EFFECTS}
        current = mode_to_name.get(light["mode"], "Rolling")
        self.effect_row.set_selected(names.index(current))
        self.color_btn.set_rgba(rgba_of_rgb(parse_hex_color(light["color"])))
        self.bright_scale.set_value(light["brightness"])
        self.speed_scale.set_value(light["speed"])
        self.dir_scale.set_value(light["direction"])
        self.colorful_row.set_active(bool(light["colorful"]))

    def apply_lighting(self):
        idx = self.effect_row.get_selected()
        mode = EFFECTS[idx][0]
        rgb = rgb_of_rgba(self.color_btn.get_rgba())
        bright = int(self.bright_scale.get_value())
        speed = int(self.speed_scale.get_value())
        direction = int(self.dir_scale.get_value())
        colorful = 1 if self.colorful_row.get_active() else 0

        def work():
            with self.controller.device() as d:
                return d.set_lighting(mode, rgb, colorful, bright, speed, direction)

        def done(ok):
            if not ok:
                self.toast("lighting command failed")
                return
            self.controller.state["light"] = {
                "mode": mode, "color": rgb_hex(rgb), "colorful": colorful,
                "brightness": bright, "speed": speed, "direction": direction,
            }
            self.controller.save()
            self.toast("Lighting applied")

        self.run_async(work, done, "Applying lighting…")

    # ---------------------------------------------------------------- per-key
    def _build_perkey(self):
        box = self._page("Per-key", "input-keyboard-symbolic")
        bar = Gtk.Box(spacing=8)
        box.append(bar)

        self.pk_color = Gtk.ColorDialogButton.new(Gtk.ColorDialog())
        self.pk_color.set_rgba(rgba_of_rgb((255, 0, 0)))
        bar.append(self.pk_color)

        paint_btn = Gtk.Button(label="Paint selected")
        paint_btn.connect("clicked", lambda *_: self.paint_selected())
        bar.append(paint_btn)

        clear_btn = Gtk.Button(label="Clear")
        clear_btn.connect("clicked", lambda *_: self.clear_paint())
        bar.append(clear_btn)

        read_btn = Gtk.Button(label="Read")
        read_btn.connect("clicked", lambda *_: self.read_perkey())
        bar.append(read_btn)

        upload_btn = Gtk.Button(label="Upload")
        upload_btn.add_css_class("suggested-action")
        upload_btn.connect("clicked", lambda *_: self.upload_perkey())
        bar.append(upload_btn)

        bar.append(label("Brightness", dim=True))
        self.pk_bright = scale(0, 5, 1, 5)
        bar.append(self.pk_bright)

        self.pk_board = Keyboard(self.layout, paint_mode=True, on_paint=self.paint_key)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        sw.set_child(self.pk_board)
        sw.set_min_content_height(320)
        sw.set_vexpand(True)
        box.append(sw)

        hint = label("Click a key, then Paint selected. Drag to paint several keys. "
                     "Upload replaces the whole per-key table.", dim=True)
        box.append(hint)

    def paint_key(self, idx):
        self.paint[idx] = rgb_of_rgba(self.pk_color.get_rgba())
        self.pk_board.set_colors(self.paint)

    def paint_selected(self):
        if self.pk_board.selected is None:
            self.toast("Select a key first")
            return
        self.paint_key(self.pk_board.selected)

    def clear_paint(self):
        self.paint = {}
        self.pk_board.set_colors(self.paint)

    def read_perkey(self):
        def work():
            with self.controller.device() as d:
                return d.read_perkey()

        def done(colors):
            if colors is None:
                self.toast("could not read per-key colours")
                return
            self.paint = dict(colors)
            self.pk_board.set_colors(self.paint)
            self.toast("Read %d keys" % len(colors))

        self.run_async(work, done, "Reading per-key colours…")

    def upload_perkey(self):
        if not self.paint:
            self.toast("Paint at least one key")
            return
        colors = dict(self.paint)
        bright = int(self.pk_bright.get_value())

        def work():
            with self.controller.device() as d:
                return d.set_perkey(colors, bright)

        def done(ok):
            self.toast("Per-key colours uploaded" if ok else "per-key upload failed")

        self.run_async(work, done, "Uploading per-key colours…")

    # ---------------------------------------------------------------- keymap
    def _build_keymap(self):
        box = self._page("Keymap", "preferences-desktop-keyboard-symbolic")
        bar = Gtk.Box(spacing=8)
        box.append(bar)
        bar.append(label("Layer", dim=True))
        self.layer_row = Gtk.DropDown.new_from_strings(["Base", "Fn"])
        bar.append(self.layer_row)
        reset_btn = Gtk.Button(label="Reset both layers")
        reset_btn.add_css_class("destructive-action")
        reset_btn.connect("clicked", lambda *_: self.reset_keymaps())
        bar.append(reset_btn)

        self.km_board = Keyboard(self.layout, on_key=self.open_remap)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        sw.set_child(self.km_board)
        sw.set_min_content_height(320)
        sw.set_vexpand(True)
        box.append(sw)
        box.append(label("Click a key to remap it. Double-click is not needed in this view.", dim=True))

    def _layer_name(self):
        return "fn" if self.layer_row.get_selected() == 1 else "base"

    def open_remap(self, idx):
        key = next((k for k in self.layout["keys"] if k["index"] == idx), None)
        title = key["label"] if key else "key %d" % idx
        layer = self._layer_name()

        win = Gtk.Window(transient_for=self, modal=True, title="Remap %s" % title)
        win.set_default_size(460, -1)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        head = Gtk.HeaderBar()
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: win.close())
        ok = Gtk.Button(label="Set")
        ok.add_css_class("suggested-action")
        head.pack_start(cancel)
        head.pack_end(ok)
        win.set_titlebar(head)
        win.set_child(outer)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_margin_top(16)
        body.set_margin_bottom(16)
        body.set_margin_start(16)
        body.set_margin_end(16)
        outer.append(body)

        body.append(label("Key %s, layer %s" % (title, layer), dim=True))
        type_row = Gtk.DropDown.new_from_strings([name for name, _ in ACTION_TYPES])
        body.append(type_row)
        entry = Gtk.Entry()
        entry.set_placeholder_text("key name, combo, media:volup, raw:05030000 …")
        body.append(entry)
        hint = label("Examples: ctrl+c · media:volup · mouse:left · shortcut:win+d · "
                     "macro:0 · raw:02000600", dim=True)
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
                    prefix = {
                        "key": "key:", "combo": "combo:", "raw": "raw:",
                        "media": "media:", "consumer": "consumer:",
                        "mouse": "mouse:", "wheel": "wheel:",
                        "shortcut": "shortcut:", "macro": "macro:",
                    }[kind]
                    entry_value = encode_action_text(prefix + text)
            except ValueError as e:
                self.toast(str(e))
                return
            table = self.controller.state["keymap"][layer]
            table[idx] = entry_value
            live = {i: e for i, e in enumerate(table) if e != [0, 0, 0, 0]}
            win.close()

            def work():
                with self.controller.device() as d:
                    return d.set_keymap(layer, live)

            def done(result):
                if result:
                    self.controller.save()
                    self.toast("Remapped %s" % title)
                else:
                    self.toast("keymap upload failed")

            self.run_async(work, done, "Uploading keymap…")

        ok.connect("clicked", commit)
        entry.connect("activate", commit)
        win.present()

    def reset_keymaps(self):
        def work():
            with self.controller.device() as d:
                return d.set_keymap("base", {}) and d.set_keymap("fn", {})

        def done(ok):
            if ok:
                self.controller.state["keymap"] = {
                    "base": [[0, 0, 0, 0] for _ in range(144)],
                    "fn": [[0, 0, 0, 0] for _ in range(144)],
                }
                self.controller.save()
                self.toast("Keymaps reset")
            else:
                self.toast("reset failed")

        self.run_async(work, done, "Resetting keymaps…")

    # -------------------------------------------------------------- settings
    def _build_settings(self):
        page = Adw.PreferencesPage()
        self.view.add_titled(page, "settings", "Settings")
        group = Adw.PreferencesGroup(title="Key behaviour")
        page.add(group)

        self.sw_alttab = Adw.SwitchRow()
        self.sw_alttab.set_title("Disable Alt+Tab")
        group.add(self.sw_alttab)
        self.sw_altf4 = Adw.SwitchRow()
        self.sw_altf4.set_title("Disable Alt+F4")
        group.add(self.sw_altf4)
        self.sw_win = Adw.SwitchRow()
        self.sw_win.set_title("Disable Win key")
        group.add(self.sw_win)

        self.sleep_row = Adw.ComboRow()
        self.sleep_row.set_title("Sleep")
        self.sleep_row.set_model(Gtk.StringList.new(["Never", "1 min", "5 min", "30 min"]))
        group.add(self.sleep_row)

        self.debounce_scale = scale(1, 5, 1, 1)
        deb_row = self._header_row("Key response", "1–5")
        deb_row.add_suffix(self.debounce_scale)
        group.add(deb_row)

        apply_btn = Gtk.Button(label="Apply settings")
        apply_btn.add_css_class("suggested-action")
        apply_btn.add_css_class("pill")
        apply_btn.connect("clicked", lambda *_: self.apply_settings())
        apply_row = self._header_row("Apply", "Send key behaviour settings")
        apply_row.add_suffix(apply_btn)
        apply_group = Adw.PreferencesGroup()
        apply_group.add(apply_row)
        page.add(apply_group)

        clock_group = Adw.PreferencesGroup(title="Clock")
        page.add(clock_group)
        clock_row = Adw.ActionRow()
        clock_row.set_title("Sync LCD clock")
        clock_row.set_subtitle("Set slot 1 to the current local time")
        clock_btn = Gtk.Button(label="Sync")
        clock_btn.connect("clicked", lambda *_: self.sync_clock())
        clock_row.add_suffix(clock_btn)
        clock_group.add(clock_row)

        st = self.controller.state["settings"]
        self.sw_alttab.set_active(bool(st["no_alttab"]))
        self.sw_altf4.set_active(bool(st["no_altf4"]))
        self.sw_win.set_active(bool(st["no_win"]))
        self.sleep_row.set_selected(clamp(st["sleep"], 0, 3))
        self.debounce_scale.set_value(st["debounce"])

    def apply_settings(self):
        kw = dict(
            no_alttab=1 if self.sw_alttab.get_active() else 0,
            no_altf4=1 if self.sw_altf4.get_active() else 0,
            no_win=1 if self.sw_win.get_active() else 0,
            sleep=self.sleep_row.get_selected(),
            debounce=int(self.debounce_scale.get_value()),
        )

        def work():
            with self.controller.device() as d:
                return d.set_settings(**kw)

        def done(ok):
            if ok:
                self.controller.state["settings"] = kw
                self.controller.save()
                self.toast("Settings applied")
            else:
                self.toast("settings command failed")

        self.run_async(work, done, "Applying settings…")

    def sync_clock(self):
        def work():
            with self.controller.device() as d:
                return d.set_clock(1)

        def done(ok):
            self.toast("Clock synced" if ok else "clock sync failed")

        self.run_async(work, done, "Syncing clock…")

    # ---------------------------------------------------------------- screen
    def _build_screen(self):
        box = self._page("LCD", "video-display-symbolic")
        row = Gtk.Box(spacing=8)
        box.append(row)
        self.screen_label = label("No image selected", dim=True)
        self.screen_label.set_hexpand(True)
        row.append(self.screen_label)
        choose = Gtk.Button(label="Choose image…")
        choose.connect("clicked", lambda *_: self.choose_screen())
        row.append(choose)

        opts = Gtk.Box(spacing=8)
        box.append(opts)
        opts.append(label("Fit", dim=True))
        self.fit_row = Gtk.DropDown.new_from_strings(["Contain", "Cover", "Stretch"])
        opts.append(self.fit_row)
        opts.append(label("Slot", dim=True))
        self.slot_spin = Gtk.SpinButton.new_with_range(1, 16, 1)
        self.slot_spin.set_value(1)
        opts.append(self.slot_spin)
        upload = Gtk.Button(label="Upload to LCD")
        upload.add_css_class("suggested-action")
        upload.connect("clicked", lambda *_: self.upload_screen())
        opts.append(upload)

        self.screen_progress = Gtk.ProgressBar()
        self.screen_progress.set_show_text(True)
        box.append(self.screen_progress)
        box.append(label("160×96 RGB565, GIF with frame delays. Uploading can take a few seconds.", dim=True))

    def choose_screen(self):
        dialog = Gtk.FileDialog()
        dialog.set_title("Choose an image or GIF")

        def done(d, result):
            try:
                gfile = d.open_finish(result)
            except GLib.Error:
                return
            self.screen_path = gfile.get_path()
            self.screen_label.set_text(os.path.basename(self.screen_path))
            self.screen_label.remove_css_class("dim-label")

        dialog.open(self, None, done)

    def upload_screen(self):
        if not self.screen_path:
            self.toast("Choose an image first")
            return
        path = self.screen_path
        fit = ["contain", "cover", "stretch"][self.fit_row.get_selected()]
        slot = int(self.slot_spin.get_value())
        self.screen_progress.set_fraction(0)

        def progress(i, n):
            GLib.idle_add(self.screen_progress.set_fraction, i / n)

        def work():
            scr = self.controller.layout["screen"]
            buf, chunks, frames, _ = screen_buffer(
                [path], scr["width"], scr["height"], scr["head"],
                fit=fit, default_delay=100, max_frames=scr["maxframes"])
            with self.controller.device() as d:
                return d.upload_screen(buf, chunks, slot=slot, progress=progress)

        def done(ok):
            if ok:
                self.screen_progress.set_fraction(1.0)
                self.controller.state["screen"] = {"slot": slot, "fit": fit, "delay": 100}
                self.controller.save()
                self.toast("LCD uploaded to slot %d" % slot)
            else:
                self.toast("LCD upload failed")

        self.run_async(work, done, "Uploading LCD…")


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
