#!/usr/bin/env python3
"""
AJAZZ AK870 / AKM870 MAX (SONiX) Linux control utility.

Talks to the keyboard's vendor HID interfaces directly through /dev/hidraw*,
without Wine, without libhidapi and without the Windows driver.

Protocol was recovered from the official "AJAZZ AK870 三模带屏RGB Keyboard
Driver" (DeviceDriver.exe Beta 1.0.0.2) and verified on the real AK870:

  command interface : usage page 0xFF13, 64-byte feature reports
  bulk interface    : usage page 0xFF68, 4096-byte output reports (screen)

Wired frame: 64-byte payload, sent with HIDIOCSFEATURE as [0x00] + payload.
ACK: HIDIOCGFEATURE returns the echo with payload[3] == 0x01 (0xFF = busy).

Usage:
    python3 ak870.py detect
    python3 ak870.py light --mode static --color ff0000 --brightness 5
    python3 ak870.py perkey --colors '{"W":"ff0000","A":"00ff00"}'
    python3 ak870.py perkey-read
    python3 ak870.py gui --open
    python3 ak870.py --help

The GUI is a small local web app served on 127.0.0.1; no extra packages
except Pillow for image/GIF uploads.
"""
from __future__ import annotations

import argparse
import base64
import copy
import datetime as _dt
import errno
import fcntl
import glob
import http.server
import io
import json
import os
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

APP_DIR = Path(__file__).resolve().parent
LAYOUT_PATH = APP_DIR / "layout.xml"
WEB_DIR = APP_DIR / "web"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ak870-linux"
STATE_PATH = CONFIG_DIR / "state.json"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ak870-linux"

# The AK870 exposes the Sonix vendor collection as 05AC:024F (Apple's VID,
# deliberately spoofed by the OEM).  2.4 GHz dongles on this family use the
# same IDs with a different HID topology.
AURORA_IDS = {("05ac", "024f")}
OPTIONAL_IDS = {("a8a5", "2266")}  # some AJAZZ 2.4G receivers

HIDIOCGFEATURE = lambda n: 0xC0000000 | (n << 16) | 0x4807  # noqa: E731
HIDIOCSFEATURE = lambda n: 0xC0000000 | (n << 16) | 0x4806  # noqa: E731

EFFECTS = [
    (0, "LED Off"),
    (1, "Static"),
    (2, "SingleOn"),
    (3, "SingleOff"),
    (4, "Glittering"),
    (5, "Falling"),
    (6, "Colourful"),
    (7, "Breath"),
    (8, "Spectrum"),
    (9, "Outward"),
    (10, "Scrolling"),
    (11, "Rolling"),
    (12, "Rotating"),
    (13, "Explode"),
    (14, "Launch"),
    (15, "Ripples"),
    (16, "Flowing"),
    (17, "Pulsating"),
    (18, "Tilt"),
    (19, "Shuttle"),
]
EFFECT_BY_NAME = {name.lower(): n for n, name in EFFECTS}
EFFECT_BY_NAME["rainbow"] = 6
EFFECT_BY_NAME["off"] = 0

MODS = {
    "lctrl": 0x01, "lshift": 0x02, "lalt": 0x04, "lgui": 0x08,
    "rctrl": 0x10, "rshift": 0x20, "ralt": 0x40, "rgui": 0x80,
    "ctrl": 0x01, "shift": 0x02, "alt": 0x04, "win": 0x08,
}

# HID keyboard usages used by the remap UI / CLI.
KEY_USAGES = {
    "none": 0x00, "a": 0x04, "b": 0x05, "c": 0x06, "d": 0x07, "e": 0x08,
    "f": 0x09, "g": 0x0A, "h": 0x0B, "i": 0x0C, "j": 0x0D, "k": 0x0E,
    "l": 0x0F, "m": 0x10, "n": 0x11, "o": 0x12, "p": 0x13, "q": 0x14,
    "r": 0x15, "s": 0x16, "t": 0x17, "u": 0x18, "v": 0x19, "w": 0x1A,
    "x": 0x1B, "y": 0x1C, "z": 0x1D,
    "1": 0x1E, "2": 0x1F, "3": 0x20, "4": 0x21, "5": 0x22, "6": 0x23,
    "7": 0x24, "8": 0x25, "9": 0x26, "0": 0x27,
    "enter": 0x28, "esc": 0x29, "escape": 0x29, "backspace": 0x2A,
    "tab": 0x2B, "space": 0x2C, "minus": 0x2D, "equal": 0x2E,
    "leftbracket": 0x2F, "rightbracket": 0x30, "backslash": 0x31,
    "semicolon": 0x33, "quote": 0x34, "tilde": 0x35, "comma": 0x36,
    "period": 0x37, "slash": 0x38, "capslock": 0x39,
    "f1": 0x3A, "f2": 0x3B, "f3": 0x3C, "f4": 0x3D, "f5": 0x3E,
    "f6": 0x3F, "f7": 0x40, "f8": 0x41, "f9": 0x42, "f10": 0x43,
    "f11": 0x44, "f12": 0x45, "printscreen": 0x46, "scrolllock": 0x47,
    "pause": 0x48, "insert": 0x49, "home": 0x4A, "pageup": 0x4B,
    "delete": 0x4C, "end": 0x4D, "pagedown": 0x4E, "right": 0x4F,
    "left": 0x50, "down": 0x51, "up": 0x52, "menu": 0x65,
    "lctrl": 0xE0, "lshift": 0xE1, "lalt": 0xE2, "lgui": 0xE3,
    "rctrl": 0xE4, "rshift": 0xE5, "ralt": 0xE6, "rgui": 0xE7,
    "fn": 0xAF,
}
USAGE_NAMES = {}
for _n, _u in KEY_USAGES.items():
    USAGE_NAMES.setdefault(_u, _n)

MEDIA_USAGES = {
    "play": 0xCD, "playpause": 0xCD, "pause": 0xCD,
    "stop": 0xB7, "previous": 0xB6, "prev": 0xB6,
    "next": 0xB5, "volup": 0xE9, "vol+": 0xE9, "voldown": 0xEA,
    "vol-": 0xEA, "mute": 0xE2,
}

CONSUMER_USAGES = {
    "mycomputer": 0x0194, "calculator": 0x0192, "mail": 0x018A,
    "media": 0x0183, "play": 0x00CD, "stop": 0x00B7, "previous": 0x00B6,
    "next": 0x00B5, "volup": 0x00E9, "voldown": 0x00EA, "mute": 0x00E2,
    "homepage": 0x0223, "refresh": 0x0227, "stopweb": 0x0226,
    "back": 0x0224, "forward": 0x0225, "favorites": 0x022A,
    "search": 0x0221,
}

SHORTCUTS = {
    "win+d": (0x08, 0x07), "win+e": (0x08, 0x08), "win+l": (0x08, 0x0F),
    "ctrl+w": (0x01, 0x1A), "alt+tab": (0x04, 0x2B),
    "ctrl+c": (0x01, 0x06), "ctrl+v": (0x01, 0x19), "ctrl+x": (0x01, 0x1B),
    "shift": (0x02, 0x00), "ctrl": (0x01, 0x00),
}

MOUSE_BUTTONS = {
    "left": 0x01, "right": 0x02, "middle": 0x04, "back": 0x08,
    "forward": 0x10, "double": 0x03,
}

# Vendor "Real-time Lighting" modes mapped onto the closest standard lighting
# effect so the UI can drive the keyboard with existing 0x13 light blocks.
REALTIME_MODES = [
    ("Static On", 1, "static"),
    ("Starlight", 4, "effect"),
    ("Fluttering", 15, "effect"),
    ("Dynamic Breathing", 7, "effect"),
    ("Colorful Fountain", 14, "effect"),
    ("Rainbow Wave", 10, "effect"),
    ("Following Currents", 16, "effect"),
    ("Peak Revolving", 12, "effect"),
    ("Turn Off Lighting", 0, "off"),
]

MUSIC_RHYTHMS = [
    "Rainbow", "Green/Yellow/Red", "Reverse Rainbow", "Gradient", "Spectrum Cycle",
    "White", "Red", "Orange", "Yellow", "Green", "Cyan", "Off", "Blue", "Purple",
    "Ambilight",
]
MUSIC_BACKGROUNDS = ["Off"] + [name for name, _mode, _kind in REALTIME_MODES[:-1]]

MUSIC_RHYTHM_FALLBACK = {
    "Rainbow": (6, "ffffff", 1), "Green/Yellow/Red": (8, "ffffff", 1),
    "Reverse Rainbow": (6, "ffffff", 1), "Gradient": (10, "ffffff", 1),
    "Spectrum Cycle": (8, "ffffff", 1), "White": (1, "ffffff", 0),
    "Red": (1, "ff0000", 0), "Orange": (1, "ff8000", 0),
    "Yellow": (1, "ffff00", 0), "Green": (1, "00ff00", 0),
    "Cyan": (1, "00ffff", 0), "Off": (0, "000000", 0),
    "Blue": (1, "0000ff", 0), "Purple": (1, "8000ff", 0),
    "Ambilight": (7, "ffffff", 1),
}


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def clamp(v, lo, hi):
    return max(lo, min(hi, v))

def battery_level(v):
    """Normalise a raw battery reply byte. 0 means 'no data', 0xFF full."""
    if not v:
        return None
    return 100 if v >= 100 else int(v)


def parse_hex_color(value: str):
    v = value.strip().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", v):
        raise ValueError("colour must be rrggbb or #rrggbb, got %r" % value)
    return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))


def rgb_hex(rgb):
    return "%02x%02x%02x" % tuple(clamp(int(c), 0, 255) for c in rgb)

def parse_colors_map(colors):
    """Normalise {index: [r,g,b] | 'rrggbb'} to JSON-friendly {str(index): [r,g,b]}."""
    out = {}
    if not isinstance(colors, dict):
        return out
    for k, v in colors.items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        if not 0 <= idx <= 143:
            continue
        try:
            rgb = parse_hex_color(v) if isinstance(v, str) else tuple(int(x) for x in v)
        except (TypeError, ValueError):
            continue
        if len(rgb) != 3:
            continue
        out[str(idx)] = [clamp(int(c), 0, 255) for c in rgb]
    return out


def report_sizes(desc: bytes):
    """Tiny HID report-descriptor walker -> {report_id: {'in','out','feature'}} in bytes."""
    sizes = {}
    report_id = 0
    size = count = 0
    i = 0
    n = len(desc)
    while i < n:
        b = desc[i]
        i += 1
        if b == 0xFE:  # long item
            if i + 1 >= n:
                break
            ln = desc[i]
            i += 1 + ln
            continue
        ln = b & 0x03
        if ln == 3:
            ln = 4
        typ = (b >> 2) & 0x03
        tag = (b >> 4) & 0x0F
        val = 0
        if i + ln <= n:
            val = int.from_bytes(desc[i:i + ln], "little")
        i += ln
        if typ == 1:  # global
            if tag == 7:       # report size (bits)
                size = val
            elif tag == 8:     # report ID
                report_id = val
            elif tag == 9:     # report count
                count = val
        elif typ == 0:  # main
            if tag in (8, 9, 11):  # input, output, feature
                kind = {8: "in", 9: "out", 11: "feature"}[tag]
                slot = sizes.setdefault(report_id, {"in": 0, "out": 0, "feature": 0})
                slot[kind] += (size * count) // 8
    return sizes


def _read(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def parse_uevent(path):
    out = {}
    raw = _read(str(Path(path) / "device" / "uevent"))
    for line in raw.decode("latin1", "replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def hid_info():
    """Return every hidraw node with parsed metadata."""
    rows = []
    for sysdir in glob.glob("/sys/class/hidraw/hidraw*"):
        name = os.path.basename(sysdir)
        ue = parse_uevent(sysdir)
        hid_id = ue.get("HID_ID", "")
        vid = pid = None
        parts = hid_id.split(":")
        if len(parts) == 3:
            try:
                vid = "%04x" % int(parts[1], 16)
                pid = "%04x" % int(parts[2], 16)
            except ValueError:
                vid = parts[1].lower()
                pid = parts[2].lower()
        desc = _read(str(Path(sysdir) / "device" / "report_descriptor"))
        sizes = report_sizes(desc)
        feat = max((v["feature"] for v in sizes.values()), default=0)
        out = max((v["out"] for v in sizes.values()), default=0)
        inb = max((v["in"] for v in sizes.values()), default=0)
        rows.append({
            "hidraw": "/dev/" + name,
            "name": ue.get("HID_NAME", ""),
            "vid": vid, "pid": pid,
            "sizes": sizes, "feature": feat, "out": out, "in": inb,
            "desc": desc,
        })
    return rows


def is_ak870(row):
    return (row["vid"], row["pid"]) in AURORA_IDS or (row["vid"], row["pid"]) in OPTIONAL_IDS


def find_wired():
    """(command_path, bulk_path) for the wired AK870, or (None, None)."""
    cmd = bulk = None
    for row in hid_info():
        if not is_ak870(row):
            continue
        has_ff13 = b"\x06\x13\xff" in row["desc"]
        if has_ff13 and row["feature"] >= 64:
            cmd = row["hidraw"]
        if row["out"] >= 4096:
            bulk = row["hidraw"]
    return cmd, bulk


def find_dongle():
    """32-byte-report AJAZZ 2.4 GHz receiver (supported Sonix dongle format)."""
    for row in hid_info():
        if (row["vid"], row["pid"]) not in AURORA_IDS:
            continue
        if row["out"] == 32 and row["in"] == 32 and row["feature"] < 64:
            return row["hidraw"]
    return None


def find_receiver():
    """Any AJAZZ 2.4 GHz receiver node, including formats we don't speak yet."""
    for row in hid_info():
        if (row["vid"], row["pid"]) in OPTIONAL_IDS:
            return row
    return None


# --------------------------------------------------------------------------- #
# layout
# --------------------------------------------------------------------------- #

PRETTY = {
    "Esc": "Esc", "Tab": "Tab", "CapsLock": "Caps", "Backspace": "Bksp",
    "Enter": "Enter", "Space": "Space", "Shift_L": "Shift", "Shift_R": "Shift",
    "Ctrl_L": "Ctrl", "Ctrl_R": "Ctrl", "Alt_L": "Alt", "Alt_R": "Alt",
    "Win_L": "Win", "app": "Menu", "Fn": "Fn", "Delete": "Del", "Insert": "Ins",
    "print": "PrtSc", "scrl lock": "ScrLk", "pause": "Pause",
    "PgUp": "PgUp", "PgDn": "PgDn", "Home": "Home", "end": "End",
}
SYMBOL_LABEL = {
    "~`": "`", "!1": "1", "@2": "2", "#3": "3", "$4": "4", "%5": "5",
    "^6": "6", "&7": "7", "*8": "8", "(9": "9", ")0": "0", "_-": "-",
    "+=": "=", "{[": "[", "}}": "]", "|\\": "\\", ":;": ";",
    "\"'": "'", ",<": ",", ".>": ".", "/?": "/",
}


def pretty_key(key):
    name = key["name"]
    if name in PRETTY:
        return PRETTY[name]
    if name in SYMBOL_LABEL:
        return SYMBOL_LABEL[name]
    if name.startswith("F") and name[1:].isdigit():
        return name
    return name


def load_layout(path: Path = LAYOUT_PATH):
    root = ET.parse(str(path)).getroot()
    kb = root.find("Keyboard")
    if kb is None:
        raise ValueError("layout.xml: no <Keyboard>")
    W, H = int(kb.get("width", 800)), int(kb.get("height", 300))
    keys = []
    for el in kb.findall("KeyItems/key"):
        keys.append({
            "code": int(el.get("code", "0"), 16),
            "name": el.get("name", ""),
            "desc": el.get("desc", ""),
            "index": int(el.get("key_index", "0")),
            "light": int(el.get("light_index", "0")),
            "row_col": el.get("row_col", ""),
            "rect": [int(el.get(x, 0)) for x in
                     ("rect_left", "rect_top", "rect_width", "rect_height")],
            "fn_disable": el.get("fnlayer_disable", "0") == "1",
            "label": pretty_key({"name": el.get("name", "")}),
        })
    keys.sort(key=lambda k: k["index"])
    scr = root.find("screen")
    screen = {
        "head": int(scr.get("gif_headlength", 256)) if scr is not None else 256,
        "maxframes": int(scr.get("gif_maxframes", 255)) if scr is not None else 255,
        "count": int(scr.get("gif_count", 1)) if scr is not None else 1,
        "width": int(scr.get("width", 160)) if scr is not None else 160,
        "height": int(scr.get("height", 96)) if scr is not None else 96,
    }
    return {"width": W, "height": H, "keys": keys, "screen": screen}


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #

def empty_layer():
    return [[0, 0, 0, 0] for _ in range(144)]

def valid_layer(table):
    return (isinstance(table, list) and len(table) == 144 and
            all(isinstance(e, list) and len(e) == 4 for e in table))

def clean_layer(table):
    if not valid_layer(table):
        return empty_layer()
    return [[int(x) & 0xFF for x in e] for e in table]

def clean_keymap(km):
    if not isinstance(km, dict):
        return {"base": empty_layer(), "fn": empty_layer()}
    return {"base": clean_layer(km.get("base")), "fn": clean_layer(km.get("fn"))}

def default_state():
    keymap = {"base": empty_layer(), "fn": empty_layer()}
    return {
        "keymap": keymap,
        "settings": {
            "no_alttab": 0, "no_altf4": 0, "no_win": 0,
            "fn_switch": 0, "sleep": 0, "debounce": 1,
        },
        "light": {"mode": 11, "color": "ffff00", "colorful": 0,
                  "brightness": 5, "speed": 3, "direction": 0},
        "screen": {"slot": 1, "fit": "contain", "delay": 100},
        "prefs": {"language": "en", "auto_start": 0, "fn_mode": "momentary"},
        "profiles": [{"name": "My Exclusive Config 1", "keymap": copy.deepcopy(keymap)}],
        "profile": 0,
        "macros": [],
        "user_lights": [{"name": "Custom Light 1", "colors": {}, "brightness": 5}],
        "realtime": [{"name": "Real-time Lighting 1", "mode": 0, "color": "ff0000",
                      "colors": {}, "brightness": 5}],
        "music": [{"name": "New Music Effect 1", "rhythm": "Rainbow",
                   "amplitude": 50, "background": "Off", "background_brightness": 100}],
    }

def normalize_state(st, data):
    st = copy.deepcopy(st)
    if not isinstance(data, dict):
        return st
    for k in ("settings", "light", "screen", "prefs"):
        if isinstance(data.get(k), dict):
            st[k].update(data[k])
    st["keymap"] = clean_keymap(data.get("keymap"))
    if isinstance(data.get("profiles"), list) and data["profiles"]:
        profiles = []
        for i, prof in enumerate(data["profiles"][:64]):
            if not isinstance(prof, dict):
                continue
            profiles.append({
                "name": str(prof.get("name") or "My Exclusive Config %d" % (i + 1))[:64],
                "keymap": clean_keymap(prof.get("keymap")),
            })
        if profiles:
            st["profiles"] = profiles
    else:
        st["profiles"] = [{"name": "My Exclusive Config 1",
                           "keymap": copy.deepcopy(st["keymap"])}]
    try:
        st["profile"] = clamp(int(data.get("profile", 0)), 0, len(st["profiles"]) - 1)
    except (TypeError, ValueError):
        st["profile"] = 0
    for k in ("macros", "user_lights", "realtime", "music"):
        if isinstance(data.get(k), list):
            st[k] = data[k][:100]
    if not isinstance(st.get("user_lights"), list) or not st["user_lights"]:
        st["user_lights"] = [{"name": "Custom Light 1", "colors": {}, "brightness": 5}]
    if not isinstance(st.get("realtime"), list) or not st["realtime"]:
        st["realtime"] = [{"name": "Real-time Lighting 1", "mode": 0, "color": "ff0000",
                           "colors": {}, "brightness": 5}]
    if not isinstance(st.get("music"), list) or not st["music"]:
        st["music"] = [{"name": "New Music Effect 1", "rhythm": "Rainbow",
                        "amplitude": 50, "background": "Off", "background_brightness": 100}]
    st["profiles"][st["profile"]]["keymap"] = copy.deepcopy(st["keymap"])
    return st

def load_state():
    st = default_state()
    try:
        data = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return st
    return normalize_state(st, data)

def save_state(st):
    profiles = st.get("profiles")
    idx = st.get("profile", 0)
    if isinstance(profiles, list) and profiles and isinstance(idx, int) and 0 <= idx < len(profiles):
        profiles[idx]["keymap"] = copy.deepcopy(st.get("keymap"))
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(STATE_PATH)

# --------------------------------------------------------------------------- #
# action encode / decode
# --------------------------------------------------------------------------- #

def action_key(usage, mods=0):
    usage = int(usage)
    if 0xE0 <= usage <= 0xE7 and not mods:
        return [0x02, 1 << (usage - 0xE0), 0, 0]
    return [0x02, int(mods) & 0xFF, usage & 0xFF, 0]


def action_mouse(button):
    b = MOUSE_BUTTONS.get(str(button).lower())
    if b is None:
        raise ValueError("unknown mouse button %r" % button)
    return [0x01, 0x01, b, 0]


def action_wheel(direction):
    d = str(direction).lower()
    if d not in ("up", "down"):
        raise ValueError("wheel direction must be up/down")
    return [0x01, 0x03, 0x01 if d == "up" else 0xFF, 0]


def action_media(name):
    u = MEDIA_USAGES.get(str(name).lower())
    if u is None:
        raise ValueError("unknown media key %r" % name)
    return [0x03, u, 0, 0]


def action_consumer(name):
    u = CONSUMER_USAGES.get(str(name).lower())
    if u is None:
        raise ValueError("unknown consumer key %r" % name)
    return [0x03, u & 0xFF, (u >> 8) & 0xFF, 0]


def action_shortcut(name):
    s = SHORTCUTS.get(str(name).lower().replace(" ", ""))
    if s is None:
        raise ValueError("unknown shortcut %r" % name)
    return [0x02, s[0], s[1], 0]


def action_macro(slot, mode=1, repeat=1):
    return [0x06, int(slot) & 0xFF, int(mode) & 0xFF, int(repeat) & 0xFF]

def action_multikey(usages):
    """Multi-key macro-style chord (vendor 0x07 a b c)."""
    vals = [int(u) & 0xFF for u in usages][:3]
    while len(vals) < 3:
        vals.append(0)
    return [0x07] + vals


def action_vendor(value):
    return [0x05, 0x02, int(value) & 0xFF, 0]


def action_disabled():
    return [0x05, 0x03, 0, 0]


def action_default():
    return [0, 0, 0, 0]


def action_raw(raw):
    if isinstance(raw, str):
        raw = raw.strip().replace(" ", "").replace("0x", "")
        if not re.fullmatch(r"[0-9a-fA-F]{8}", raw):
            raise ValueError("raw action must be 8 hex digits")
        return [int(raw[i:i + 2], 16) for i in (0, 2, 4, 6)]
    return [int(x) & 0xFF for x in raw]


def encode_action_text(text):
    """Parse a CLI action string."""
    t = text.strip()
    if not t or t.lower() == "default":
        return action_default()
    low = t.lower()
    if low == "disabled":
        return action_disabled()
    if low.startswith("raw:"):
        return action_raw(t[4:])
    if low.startswith("key:"):
        v = t[4:].strip()
        usage = int(v, 0) if re.fullmatch(r"0x[0-9a-fA-F]+|\d+", v) else KEY_USAGES.get(v.lower())
        if usage is None:
            raise ValueError("unknown key %r" % v)
        return action_key(usage)
    if low.startswith("combo:"):
        v = t[6:].strip()
        mods = 0
        parts = re.split(r"[+,]", v)
        usage = 0
        for p in parts:
            p = p.strip().lower()
            if p in MODS:
                mods |= MODS[p]
            elif re.fullmatch(r"0x[0-9a-fA-F]+|\d+", p):
                usage = int(p, 0)
            else:
                u = KEY_USAGES.get(p)
                if u is None:
                    raise ValueError("unknown combo part %r" % p)
                usage = u
        return action_key(usage, mods)
    if low.startswith("mouse:"):
        return action_mouse(t[6:])
    if low.startswith("wheel:"):
        return action_wheel(t[6:])
    if low.startswith("media:"):
        return action_media(t[6:])
    if low.startswith("consumer:"):
        return action_consumer(t[9:])
    if low.startswith("shortcut:"):
        return action_shortcut(t[9:])
    if low.startswith("vendor:"):
        return action_vendor(int(t[7:], 0))
    if low.startswith("macro:"):
        body = t[6:]
        bits = [int(x, 0) for x in body.split(",")]
        return action_macro(*bits)
    if low.startswith("multi:"):
        parts = [p.strip() for p in t[6:].split(",") if p.strip()]
        if not 1 <= len(parts) <= 3:
            raise ValueError("multi: expects 1-3 comma-separated keys")
        usages = []
        for p in parts:
            if re.fullmatch(r"0x[0-9a-fA-F]+|\d+", p):
                usages.append(int(p, 0))
            else:
                u = KEY_USAGES.get(p.lower())
                if u is None:
                    raise ValueError("unknown multi key %r" % p)
                usages.append(u)
        return action_multikey(usages)
    # bare key name
    u = KEY_USAGES.get(low)
    if u is not None:
        return action_key(u)
    raise ValueError("cannot parse action %r" % text)


def decode_action(entry):
    e = [int(x) & 0xFF for x in entry]
    if e == [0, 0, 0, 0]:
        return {"type": "default", "text": "Default"}
    if e[0] == 0x05 and e[1] == 0x03:
        return {"type": "disabled", "text": "Disabled"}
    if e[0] == 0x05 and e[1] == 0x02:
        return {"type": "vendor", "value": e[2], "text": "Host action #%d" % e[2]}
    if e[0] == 0x06:
        return {"type": "macro", "slot": e[1], "mode": e[2], "repeat": e[3],
                "text": "Macro %d (mode %d, repeat %d)" % (e[1], e[2], e[3])}
    if e[0] == 0x07:
        names = [USAGE_NAMES.get(x, "0x%02x" % x) for x in e[1:4] if x]
        return {"type": "multi", "keys": e[1:4],
                "text": "Multi: " + "+".join(names)}
    if e[0] == 0x01 and e[1] == 0x01:
        rev = {v: k for k, v in MOUSE_BUTTONS.items()}
        return {"type": "mouse", "button": rev.get(e[2], e[2]),
                "text": "Mouse: %s" % rev.get(e[2], e[2])}
    if e[0] == 0x01 and e[1] == 0x03:
        return {"type": "wheel", "direction": "up" if e[2] == 1 else "down",
                "text": "Wheel %s" % ("up" if e[2] == 1 else "down")}
    if e[0] == 0x03:
        usage = e[1] | (e[2] << 8)
        for name, u in CONSUMER_USAGES.items():
            if u == usage:
                return {"type": "consumer", "name": name, "usage": usage,
                        "text": "Consumer: %s" % name}
        return {"type": "consumer", "usage": usage, "text": "Consumer 0x%04x" % usage}
    if e[0] == 0x02:
        mods, usage = e[1], e[2]
        if usage == 0 and mods:
            for name, bit in MODS.items():
                if len(name) > 4 and bit == mods:
                    return {"type": "key", "usage": 0xE0 + list(MODS).index(name),
                            "mods": 0, "text": name}
        modtxt = "+".join(n for n, b in (("Ctrl", 1), ("Shift", 2), ("Alt", 4), ("Win", 8))
                          if mods & b)
        keytxt = USAGE_NAMES.get(usage, "0x%02x" % usage)
        return {"type": "key", "usage": usage, "mods": mods,
                "text": (modtxt + "+" if modtxt else "") + keytxt}
    return {"type": "raw", "raw": e, "text": "Raw " + " ".join("%02x" % x for x in e)}


# --------------------------------------------------------------------------- #
# protocol builders
# --------------------------------------------------------------------------- #

def cmd_payload(cid, b2=0, b8=0, b9=0):
    p = bytearray(64)
    p[0], p[1], p[2], p[8], p[9] = 0x04, cid & 0xFF, b2 & 0xFF, b8 & 0xFF, b9 & 0xFF
    return p


def light_block(mode, rgb=(255, 255, 255), colorful=0, brightness=5, speed=3, direction=0):
    p = bytearray(64)
    p[0] = int(mode) & 0xFF
    if mode:
        p[1], p[2], p[3] = (clamp(int(c), 0, 255) for c in rgb)
        p[8] = 1 if colorful else 0
        p[9] = clamp(int(brightness), 0, 5)
        p[10] = clamp(int(speed), 0, 5)
        p[11] = clamp(int(direction), 0, 3)
    p[14], p[15] = 0xAA, 0x55
    return p


def perkey_table(colors):
    """colors: {key_index: (r,g,b)} -> 576-byte table."""
    t = bytearray(576)
    for idx, rgb in colors.items():
        idx = int(idx)
        if 1 <= idx <= 143:
            r, g, b = (clamp(int(c), 0, 255) for c in rgb)
            t[idx * 4:idx * 4 + 4] = bytes([idx, r, g, b])
    t[574:576] = b"\xAA\x55"
    return bytes(t)


def keymap_table(entries):
    """entries: {key_index: [b0,b1,b2,b3]} -> 576-byte table."""
    t = bytearray(576)
    for idx, entry in entries.items():
        idx = int(idx)
        if 0 <= idx <= 143:
            t[idx * 4:idx * 4 + 4] = bytes(int(x) & 0xFF for x in entry)
    t[574:576] = b"\xAA\x55"
    return bytes(t)


def settings_block(no_alttab=0, no_altf4=0, no_win=0, fn_switch=0, sleep=0, debounce=1):
    p = bytearray(64)
    p[1] = 0x01
    p[2], p[3], p[4] = (1 if no_alttab else 0, 1 if no_altf4 else 0, 1 if no_win else 0)
    p[5] = int(fn_switch) & 0xFF
    p[6] = int(sleep) & 0xFF
    p[8] = clamp(int(debounce), 1, 5)
    p[62], p[63] = 0xAA, 0x55
    return bytes(p)


def clock_block(slot=1, now=None):
    now = now or _dt.datetime.now()
    p = bytearray(64)
    p[1] = int(slot) & 0xFF
    p[2] = 0x5A
    p[3:9] = bytes([now.year % 2000, now.month, now.day,
                    now.hour, now.minute, now.second])
    p[10] = (now.weekday() + 1) % 7  # Sunday = 0
    p[62], p[63] = 0xAA, 0x55
    return bytes(p)


def rgb565_bytes(image):
    """Pillow RGB image -> little-endian RGB565 bytes (row major)."""
    out = bytearray()
    data = image.tobytes()
    for i in range(0, len(data), 3):
        r, g, b = data[i], data[i + 1], data[i + 2]
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        out.append(v & 0xFF)
        out.append(v >> 8)
    return bytes(out)


def fit_image(image, width, height, mode="contain"):
    from PIL import Image
    mode = (mode or "contain").lower()
    if mode == "stretch":
        return image.resize((width, height), Image.LANCZOS)
    iw, ih = image.size
    if mode == "cover":
        scale = max(width / iw, height / ih)
    else:
        scale = min(width / iw, height / ih)
    nw, nh = max(1, round(iw * scale)), max(1, round(ih * scale))
    img = image.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new("RGB", (width, height), (0, 0, 0))
    canvas.paste(img, ((width - nw) // 2, (height - nh) // 2))
    return canvas


def screen_buffer(paths, width, height, head_len=256, fit="contain", default_delay=100,
                  max_frames=255):
    """Build the AK870 LCD animation payload from image/GIF files."""
    from PIL import Image, ImageSequence
    frames, delays = [], []
    for path in paths:
        im = Image.open(path)
        for frame in ImageSequence.Iterator(im):
            rgb = frame.convert("RGB")
            frames.append(fit_image(rgb, width, height, fit))
            d = frame.info.get("duration", im.info.get("duration", default_delay))
            delays.append(int(d or default_delay))
            if len(frames) >= max_frames:
                break
        if len(frames) >= max_frames:
            break
    if not frames:
        raise ValueError("no frames in input")
    header = bytearray([0xFF] * head_len)
    header[0] = len(frames) & 0xFF
    for i, d in enumerate(delays[:head_len - 1]):
        header[1 + i] = clamp(max(1, d // 2), 1, 255)
    buf = bytearray(header)
    for fr in frames:
        buf += rgb565_bytes(fr)
    chunks = (len(buf) + 4095) // 4096
    buf += b"\xFF" * (chunks * 4096 - len(buf))
    return bytes(buf), chunks, len(frames), delays

def screen_frames_from_file(path, width, height, fit="contain", default_delay=100,
                            max_frames=255):
    """Decode image/GIF into (list of RGB565 bytes, list of delays ms)."""
    from PIL import Image, ImageSequence
    frames, delays = [], []
    im = Image.open(path)
    for frame in ImageSequence.Iterator(im):
        rgb = frame.convert("RGB")
        frames.append(rgb565_bytes(fit_image(rgb, width, height, fit)))
        d = frame.info.get("duration", im.info.get("duration", default_delay))
        delays.append(int(d or default_delay))
        if len(frames) >= max_frames:
            break
    if not frames:
        raise ValueError("no frames in input")
    return frames, delays

def screen_buffer_from_frames(frames, delays, width, height, head_len=256, max_frames=255):
    """Build an LCD payload from raw little-endian RGB565 frames."""
    if not frames:
        raise ValueError("no frames")
    frames = list(frames)[:max_frames]
    delays = list(delays or [])
    expected = width * height * 2
    for i, fr in enumerate(frames):
        if not isinstance(fr, (bytes, bytearray)) or len(fr) != expected:
            raise ValueError("frame %d must be %d bytes of RGB565" % (i, expected))
        if i >= len(delays):
            delays.append(100)
    header = bytearray([0xFF] * head_len)
    header[0] = len(frames) & 0xFF
    for i, d in enumerate(delays[:head_len - 1]):
        header[1 + i] = clamp(max(1, int(d) // 2), 1, 255)
    buf = bytearray(header)
    for fr in frames:
        buf += fr
    chunks = (len(buf) + 4095) // 4096
    buf += b"\xFF" * (chunks * 4096 - len(buf))
    return bytes(buf), chunks, len(frames), delays

def rgb565_bytes_to_image(data, width, height):
    from PIL import Image
    out = bytearray(width * height * 3)
    j = 0
    for i in range(0, len(data), 2):
        v = data[i] | (data[i + 1] << 8)
        r = (v >> 11) & 0x1F
        g = (v >> 5) & 0x3F
        b = v & 0x1F
        out[j] = (r << 3) | (r >> 2)
        out[j + 1] = (g << 2) | (g >> 4)
        out[j + 2] = (b << 3) | (b >> 2)
        j += 3
    return Image.frombytes("RGB", (width, height), bytes(out))

def screen_frames_to_gif(frames, delays, width, height):
    """Encode raw RGB565 frames to an animated GIF (needs Pillow)."""
    if not frames:
        raise ValueError("no frames")
    from PIL import Image
    images = [rgb565_bytes_to_image(bytes(fr), width, height) for fr in frames]
    ms = [max(20, int(d or 100)) for d in delays]
    if len(images) > len(ms):
        ms += [100] * (len(images) - len(ms))
    bio = io.BytesIO()
    images[0].save(bio, format="GIF", save_all=True, append_images=images[1:],
                   duration=ms[:len(images)], loop=0, optimize=False)
    return bio.getvalue()

def write_autostart(enabled):
    """Create/remove the user autostart entry for the desktop app."""
    autostart = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart"
    path = autostart / "ajazz-ak870-keyboard-driver.desktop"
    if not enabled:
        try:
            path.unlink()
        except OSError:
            pass
        return
    exe = shutil.which("ak870")
    exec_line = ("%s desktop" % exe) if exe else ("%s %s desktop" % (sys.executable, APP_DIR / "ak870.py"))
    autostart.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[Desktop Entry]\nType=Application\nName=AJAZZ AK870 RGB Keyboard Driver\n"
        "Comment=Open AK870 control panel at login\nExec=%s\nIcon=ajazz-ak870-keyboard-driver\n"
        "Terminal=false\nX-GNOME-Autostart-enabled=true\n" % exec_line)


# --------------------------------------------------------------------------- #
# wired transport
# --------------------------------------------------------------------------- #

class DeviceError(RuntimeError):
    pass


class WiredDevice:
    def __init__(self, cmd_path, bulk_path=None, delay=0.035, dry=False):
        self.cmd_path = cmd_path
        self.bulk_path = bulk_path
        self.delay = delay
        self.dry = dry
        self.fd = None
        self.bfd = None
        if not dry:
            try:
                self.fd = os.open(cmd_path, os.O_RDWR)
            except OSError as e:
                raise DeviceError(
                    "cannot open %s: %s\n"
                    "Install the udev rule (udev/99-ajazz-ak870.rules) or run with sudo."
                    % (cmd_path, e.strerror)) from e
            if bulk_path:
                try:
                    self.bfd = os.open(bulk_path, os.O_RDWR)
                except OSError:
                    self.bfd = None

    def close(self):
        for fd in (self.fd, self.bfd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.fd = self.bfd = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    # -- raw -------------------------------------------------------------
    def _get(self):
        if self.dry:
            return bytes(65)
        buf = bytearray(65)
        return bytes(fcntl.ioctl(self.fd, HIDIOCGFEATURE(65), bytes(buf)))

    def _set(self, payload):
        if self.dry:
            return
        data = bytes([0]) + bytes(payload).ljust(64, b"\x00")[:64]
        fcntl.ioctl(self.fd, HIDIOCSFEATURE(65), data)

    def send(self, payload, ack=True, retries=30):
        if self.dry:
            return True, None
        last = None
        for _ in range(retries):
            time.sleep(self.delay)
            self._set(payload)
            if not ack:
                return True, None
            time.sleep(self.delay)
            last = self._get()
            if len(last) > 4 and last[4] == 0x01:
                return True, last
            if len(last) > 4 and last[4] == 0xFF:
                time.sleep(0.06)
                continue
            return False, last
        return False, last

    def cmd(self, cid, b2=0, b8=0, b9=0, ack=True):
        return self.send(cmd_payload(cid, b2, b8, b9), ack=ack)

    def block(self, data):
        for i in range(0, len(data), 64):
            time.sleep(self.delay)
            self._set(data[i:i + 64])

    def query(self, payload, packets):
        """FEAT_QUERY: send command, skip ACK echoes, return packets*64 bytes."""
        if self.dry:
            return bytes(packets * 64)
        time.sleep(self.delay)
        self._set(payload)
        time.sleep(0.05)
        first = None
        for _ in range(300):
            r = self._get()
            if r[1] == 0x04 and r[2] == payload[1] and r[4] == 0x01:
                time.sleep(0.01)
                continue
            first = r
            break
        if first is None:
            return None
        out = bytearray(first[1:65])
        for _ in range(packets - 1):
            time.sleep(0.03)
            out += self._get()[1:65]
        return bytes(out[:packets * 64])

    def battery(self):
        """Battery query: unnumbered feature report, opcode 0x20 sub 0x01."""
        if self.dry:
            return None
        p = bytearray(64)
        p[0], p[1] = 0x20, 0x01
        self._set(p)
        for _ in range(6):
            time.sleep(0.03)
            r = self._get()
            if len(r) >= 5 and r[1] == 0x20:
                return battery_level(r[4])
        return None

    # -- bulk ------------------------------------------------------------
    def write_bulk(self, chunk):
        if self.dry:
            return
        if not self.bfd:
            raise DeviceError("bulk interface (screen) not found")
        data = b"\x00" + bytes(chunk).ljust(4096, b"\x00")[:4096]
        off = 0
        while off < len(data):
            off += os.write(self.bfd, data[off:])

    def read_bulk(self, timeout=0.3):
        if self.dry or not self.bfd:
            return b""
        r, _, _ = select.select([self.bfd], [], [], timeout)
        if not r:
            return b""
        try:
            return os.read(self.bfd, 4097)
        except OSError:
            return b""

    # -- transactions ----------------------------------------------------
    def abort(self):
        self.send(cmd_payload(0xF0), ack=False)
        time.sleep(0.15)

    def start(self):
        return self.cmd(0x18)[0]

    def save(self):
        return self.cmd(0x02)[0]

    def finish(self):
        self.send(cmd_payload(0xF0), ack=False)

    def set_lighting(self, mode, rgb=(255, 255, 255), colorful=0, brightness=5,
                     speed=3, direction=0):
        blk = light_block(mode, rgb, colorful, brightness, speed, direction)
        for _ in range(3):
            self.abort()
            if not self.start():
                time.sleep(0.2)
                continue
            if not self.cmd(0x13, b8=1)[0]:
                continue
            self.send(blk, ack=False)
            if self.save():
                self.finish()
                return True
            self.finish()
            time.sleep(0.3)
        return False

    def read_perkey(self):
        data = self.query(cmd_payload(0xF5, b8=9), 9)
        self.save()
        self.finish()
        if not data or len(data) < 576:
            return None
        colors = {}
        for k in range(1, 144):
            e = data[k * 4:k * 4 + 4]
            if len(e) == 4 and e[0] == k:
                colors[k] = (e[1], e[2], e[3])
        return colors

    def set_perkey(self, colors, brightness=5):
        table = perkey_table(colors)
        for _ in range(3):
            self.abort()
            if not self.start():
                continue
            if not self.cmd(0x13, b8=1)[0]:
                continue
            self.send(light_block(0x80, brightness=brightness), ack=False)
            if not self.save():
                self.finish()
                time.sleep(0.2)
                continue
            self.finish()
            time.sleep(0.15)
            if not self.start():
                continue
            if not self.cmd(0x23, b8=9)[0]:
                continue
            self.block(table)
            if self.save():
                self.finish()
                return True
            self.finish()
            time.sleep(0.2)
        return False

    def set_keymap(self, layer, entries):
        table = keymap_table(entries)
        cid = 0x27 if layer == "fn" else 0x11
        for _ in range(3):
            self.abort()
            if not self.start():
                continue
            if not self.cmd(cid, b8=9)[0]:
                continue
            self.block(table)
            if self.save():
                self.finish()
                return True
            self.finish()
            time.sleep(0.2)
        return False

    def set_settings(self, **kw):
        blk = settings_block(**kw)
        for _ in range(3):
            self.abort()
            if not self.start():
                continue
            if not self.cmd(0x17, b2=1, b8=1)[0]:
                continue
            self.send(blk, ack=False)
            if self.save():
                return True
            time.sleep(0.2)
        return False

    def set_clock(self, slot=1, now=None):
        blk = clock_block(slot, now)
        for _ in range(3):
            self.abort()
            if not self.start():
                continue
            if not self.cmd(0x28, b8=1)[0]:
                continue
            self.send(blk, ack=False)
            if self.save():
                return True
            time.sleep(0.2)
        return False

    def upload_screen(self, buf, chunks, slot=1, progress=None):
        for attempt in range(2):
            self.abort()
            if not self.start():
                continue
            p = cmd_payload(0x72, b2=slot, b8=chunks & 0xFF, b9=(chunks >> 8) & 0xFF)
            if not self.send(p, ack=True)[0]:
                continue
            ok = True
            for i in range(chunks):
                try:
                    self.write_bulk(buf[i * 4096:(i + 1) * 4096])
                except OSError as e:
                    ok = False
                    break
                self.read_bulk(0.3)
                if progress:
                    progress(i + 1, chunks)
            if ok and self.save():
                self.finish()
                return True
            self.finish()
            time.sleep(0.3)
        return False

    def upload_macro(self, image, packets):
        for _ in range(3):
            self.abort()
            if not self.cmd(0x19)[0]:
                continue
            if not self.cmd(0x15, b8=packets)[0]:
                continue
            time.sleep(0.03)
            self.block(image)
            time.sleep(0.03)
            if self.save():
                return True
            time.sleep(0.2)
        return False


# --------------------------------------------------------------------------- #
# 2.4 GHz dongle transport (experimental)
# --------------------------------------------------------------------------- #

class DongleDevice:
    """32-byte output/input reports with 8-bit checksum (Sonix dongle)."""
    def __init__(self, path, dry=False):
        self.path = path
        self.dry = dry
        self.fd = None
        if not dry:
            self.fd = os.open(path, os.O_RDWR)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def send(self, cmd, length=0, idx=0, data=b"", tries=20):
        f = bytearray(33)
        f[1], f[2], f[3] = cmd & 0xFF, length & 0xFF, idx & 0xFF
        f[4:4 + len(data)] = data[:28]
        f[32] = sum(f[0:32]) & 0xFF
        if self.dry:
            return bytes(f[1:])
        os.write(self.fd, bytes(f))
        time.sleep(0.005)
        for _ in range(tries):
            r, _, _ = select.select([self.fd], [], [], 0.02)
            if r:
                rep = os.read(self.fd, 33)
                if len(rep) >= 3 and rep[0] == cmd and rep[1] == f[2] and rep[2] == f[3]:
                    return rep
            time.sleep(0.01)
        return None

    def block(self, cmd, data):
        for i in range(0, len(data), 28):
            part = data[i:i + 28]
            self.send(cmd, len(part), i // 28, part)
            time.sleep(0.002)

    def battery(self):
        r = self.send(0x20, 0x01)
        return battery_level(r[3]) if r and len(r) > 3 else None

    def set_lighting(self, mode, rgb=(255, 255, 255), colorful=0, brightness=5,
                     speed=3, direction=0):
        blk = light_block(mode, rgb, colorful, brightness, speed, direction)[:16]
        return self.send(0x05, 0x10, 0, blk) is not None

    def set_perkey(self, colors, brightness=5):
        hdr = light_block(0x80, brightness=brightness)[:16]
        if self.send(0x05, 0x10, 0, hdr) is None:
            return False
        self.block(0x14, perkey_table(colors))
        return True

    def set_keymap(self, layer, entries):
        cmd = 0x12 if layer == "fn" else 0x10
        self.block(cmd, keymap_table(entries))
        return True

    def set_settings(self, **kw):
        d = bytearray(settings_block(**kw)[:16])
        d[14:16] = b"\xAA\x55"
        return self.send(0x07, 0x10, 0, bytes(d)) is not None

    def set_clock(self, slot=1, now=None):
        d = bytearray(clock_block(slot, now)[:16])
        d[14:16] = b"\xAA\x55"
        return self.send(0x0C, 0x10, 0, bytes(d)) is not None


# --------------------------------------------------------------------------- #
# device factory / controller
# --------------------------------------------------------------------------- #

class Controller:
    def __init__(self, dry=False):
        self.dry = dry
        self.layout = load_layout()
        self.state = load_state()
        self._lock = threading.Lock()
        self.last_error = None

    @contextmanager
    def device(self):
        with self._lock:
            cmd, bulk = find_wired()
            if cmd:
                d = WiredDevice(cmd, bulk, dry=self.dry)
                try:
                    yield d
                finally:
                    d.close()
                return
            dongle = find_dongle()
            if dongle:
                d = DongleDevice(dongle, dry=self.dry)
                try:
                    yield d
                finally:
                    d.close()
                return
            raise DeviceError(
                "AK870 not found. Plug the keyboard in USB (wired) mode, or install "
                "the udev rule if /dev/hidraw* is root-only.")

    def save(self):
        if not self.dry:
            save_state(self.state)

    def status(self):
        cmd, bulk = find_wired()
        dongle = find_dongle()
        info = None
        for row in hid_info():
            if row["hidraw"] == cmd or row["hidraw"] == bulk:
                info = row
                break
        return {
            "connected": bool(cmd or dongle),
            "transport": "wired" if cmd else ("2.4g" if dongle else None),
            "cmd_path": cmd, "bulk_path": bulk, "dongle_path": dongle,
            "name": info["name"] if info else None,
            "vid": info["vid"] if info else None,
            "pid": info["pid"] if info else None,
            "layout": self.layout,
            "effects": [{"value": n, "name": name} for n, name in EFFECTS],
            "realtime_modes": [{"name": name, "effect": eff, "kind": kind}
                               for name, eff, kind in REALTIME_MODES],
            "music_rhythms": MUSIC_RHYTHMS,
            "music_backgrounds": MUSIC_BACKGROUNDS,
            "key_usages": KEY_USAGES,
            "media_usages": MEDIA_USAGES,
            "consumer_usages": CONSUMER_USAGES,
            "shortcuts": SHORTCUTS,
            "mouse_buttons": MOUSE_BUTTONS,
            "state": self.state,
        }

    def battery(self):
        """Charge percent, or None when the transport has no battery data."""
        try:
            with self.device() as d:
                return d.battery() if hasattr(d, "battery") else None
        except (DeviceError, OSError):
            return None


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _resolve_key(layout, token):
    token = str(token).strip()
    if re.fullmatch(r"0x[0-9a-fA-F]+|\d+", token):
        return int(token, 0)
    low = token.lower()
    for key in layout["keys"]:
        if low in (key["name"].lower(), key["desc"].lower(),
                   key["label"].lower(), key["row_col"].lower()):
            return key["index"]
    # also allow "W", "A", "space" by label
    for key in layout["keys"]:
        if key["label"].lower() == low:
            return key["index"]
    raise ValueError("unknown key %r" % token)


def _print(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cmd_detect(args):
    rows = hid_info()
    if args.json:
        _print([{k: v for k, v in r.items() if k != "desc"} for r in rows])
        return 0
    print("hidraw nodes:")
    for r in rows:
        if (r["vid"], r["pid"]) in AURORA_IDS:
            mark = " <- AK870"
        elif (r["vid"], r["pid"]) in OPTIONAL_IDS:
            mark = " <- AJAZZ 2.4G"
        else:
            mark = ""
        print("  %-14s %s:%s  %-28s feat=%-4d out=%-5d in=%-4d%s" % (
            r["hidraw"], r["vid"], r["pid"], r["name"], r["feature"], r["out"], r["in"], mark))
    cmd, bulk = find_wired()
    dongle = find_dongle()
    recv = find_receiver()
    print()
    print("wired command :", cmd or "not found")
    print("wired bulk    :", bulk or "not found")
    print("2.4G dongle   :", dongle or "not found")
    if recv and not dongle:
        print("               receiver %s (%s:%s) uses an unsupported 64-byte frame; plug in USB for full control"
              % (recv["hidraw"], recv["vid"], recv["pid"]))
    return 0 if (cmd or dongle) else 1


def cmd_light(args):
    c = Controller(dry=args.dry_run)
    mode = args.mode
    if mode is not None and not re.fullmatch(r"\d+", str(mode)):
        mode = EFFECT_BY_NAME.get(str(mode).lower())
        if mode is None:
            raise SystemExit("unknown effect %r (use --list-effects)" % args.mode)
    mode = 11 if mode is None else int(mode)
    rgb = parse_hex_color(args.color) if args.color else (255, 255, 0)
    with c.device() as d:
        ok = d.set_lighting(mode, rgb, args.colorful, args.brightness,
                            args.speed, args.direction)
    if not ok:
        raise SystemExit("lighting command failed")
    c.state["light"] = {"mode": mode, "color": rgb_hex(rgb), "colorful": int(args.colorful),
                        "brightness": args.brightness, "speed": args.speed,
                        "direction": args.direction}
    c.save()
    print("lighting set: mode=%s colour=%s brightness=%d speed=%d direction=%d" %
          (mode, rgb_hex(rgb), args.brightness, args.speed, args.direction))
    return 0


def cmd_perkey(args):
    colors = {}
    if args.colors:
        raw = json.loads(args.colors)
        for k, v in raw.items():
            idx = _resolve_key(load_layout(), k)
            colors[idx] = parse_hex_color(v)
    elif args.from_stdin:
        raw = json.load(sys.stdin)
        for k, v in raw.items():
            idx = _resolve_key(load_layout(), k)
            colors[idx] = parse_hex_color(v)
    else:
        raise SystemExit("use --colors '{\"W\":\"ff0000\"}' or --from-stdin")
    c = Controller(dry=args.dry_run)
    with c.device() as d:
        ok = d.set_perkey(colors, args.brightness)
    if not ok:
        raise SystemExit("per-key command failed")
    print("per-key colours applied to %d keys" % len(colors))
    return 0


def cmd_perkey_read(args):
    c = Controller(dry=args.dry_run)
    with c.device() as d:
        colors = d.read_perkey()
    if colors is None:
        raise SystemExit("could not read per-key colours")
    layout = c.layout
    by_name = {k["index"]: k for k in layout["keys"]}
    if args.json:
        _print({str(k): rgb_hex(v) for k, v in sorted(colors.items())})
    else:
        for k in sorted(colors):
            key = by_name.get(k)
            label = key["label"] if key else "key%d" % k
            print("%-8s #%3d  #%s" % (label, k, rgb_hex(colors[k])))
    return 0


def cmd_remap(args):
    c = Controller(dry=args.dry_run)
    layout = c.layout
    layer = args.layer
    if args.reset:
        c.state["keymap"][layer] = empty_layer()
    if args.json_file:
        raw = json.loads(Path(args.json_file).read_text())
        for k, v in raw.items():
            idx = _resolve_key(layout, k)
            c.state["keymap"][layer][idx] = encode_action_text(v) if isinstance(v, str) else action_raw(v)
    for item in args.set or []:
        if "=" not in item:
            raise SystemExit("--set expects KEY=ACTION")
        k, v = item.split("=", 1)
        idx = _resolve_key(layout, k)
        c.state["keymap"][layer][idx] = encode_action_text(v)
    entries = {i: e for i, e in enumerate(c.state["keymap"][layer]) if e != [0, 0, 0, 0]}
    with c.device() as d:
        ok = d.set_keymap(layer, entries)
    if not ok:
        raise SystemExit("keymap upload failed")
    c.save()
    print("keymap %s layer uploaded (%d remapped keys)" % (layer, len(entries)))
    return 0


def cmd_settings(args):
    c = Controller(dry=args.dry_run)
    kw = dict(no_alttab=int(args.no_alttab), no_altf4=int(args.no_altf4),
              no_win=int(args.no_win), fn_switch=args.fn_switch,
              sleep=args.sleep, debounce=args.debounce)
    with c.device() as d:
        ok = d.set_settings(**kw)
    if not ok:
        raise SystemExit("settings command failed")
    c.state["settings"] = kw
    c.save()
    print("settings applied")
    return 0


def cmd_clock(args):
    c = Controller(dry=args.dry_run)
    with c.device() as d:
        ok = d.set_clock(args.slot)
    if not ok:
        raise SystemExit("clock sync failed")
    print("clock synced to %s (slot %d)" % (_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), args.slot))
    return 0


def cmd_screen(args):
    layout = load_layout()
    scr = layout["screen"]
    buf, chunks, frames, delays = screen_buffer(
        args.image, scr["width"], scr["height"], scr["head"],
        fit=args.fit, default_delay=args.delay, max_frames=scr["maxframes"])
    print("prepared %d frame(s), %d bytes, %d chunk(s) of 4096" % (frames, len(buf), chunks))
    if args.dry_run:
        print("dry run: not sending")
        return 0
    c = Controller()
    last = [-1]

    def progress(i, n):
        if i == n or i - last[0] >= max(1, n // 20):
            last[0] = i
            print("  %d/%d" % (i, n))

    with c.device() as d:
        ok = d.upload_screen(buf, chunks, slot=args.slot, progress=progress)
    if not ok:
        raise SystemExit("screen upload failed")
    c.state["screen"] = {"slot": args.slot, "fit": args.fit, "delay": args.delay}
    c.save()
    print("screen uploaded to slot %d" % args.slot)
    return 0


def cmd_macro(args):
    spec = json.loads(Path(args.json).read_text())
    from macro import build_macro_image  # local helper file
    image, packets, offsets = build_macro_image(spec)
    c = Controller(dry=args.dry_run)
    with c.device() as d:
        ok = d.upload_macro(image, packets)
        if ok and args.bind:
            idx = _resolve_key(c.layout, args.bind)
            slot = int(spec["macros"][0].get("slot", 0))
            c.state["keymap"]["base"][idx] = action_macro(slot)
            d.set_keymap("base", {i: e for i, e in enumerate(c.state["keymap"]["base"])
                                  if e != [0, 0, 0, 0]})
    if not ok:
        raise SystemExit("macro upload failed")
    c.save()
    print("macro uploaded (%d packets)" % packets)
    return 0


def cmd_reset_keys(args):
    c = Controller(dry=args.dry_run)
    with c.device() as d:
        ok = d.set_keymap("base", {}) and d.set_keymap("fn", {})
    if not ok:
        raise SystemExit("reset failed")
    c.state["keymap"] = {"base": empty_layer(), "fn": empty_layer()}
    c.save()
    print("keymap reset to factory defaults (lighting/macros untouched)")
    return 0


def cmd_native(args):
    try:
        import ak870_native
    except ImportError as e:
        print("native UI needs gtk4, libadwaita and python-gobject: %s" % e,
              file=sys.stderr)
        return 1
    return ak870_native.run()


def cmd_gui(args):
    start_server(args.host, args.port, open_browser=args.open)
    return 0


BROWSER_CANDIDATES = (
    "brave", "google-chrome-stable", "chromium",
    "brave-browser", "google-chrome", "microsoft-edge-stable",
)


def find_app_browser():
    override = os.environ.get("AK870_BROWSER")
    if override:
        path = shutil.which(override) or (override if os.path.exists(override) else None)
        if path:
            return path
    for name in BROWSER_CANDIDATES:
        path = shutil.which(name)
        if path:
            return path
    return None


def open_app_window(url):
    exe = find_app_browser()
    if not exe:
        return None
    profile = CACHE_DIR / "browser"
    profile.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        "--app=" + url + "?desktop=1",
        "--user-data-dir=" + str(profile),
        "--class=Ak870Linux",
        "--window-size=1280,820",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-features=Translate",
    ]
    try:
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        print("cannot start %s: %s" % (exe, e), file=sys.stderr)
        return None


def cmd_desktop(args):
    url = "http://127.0.0.1:%d/" % args.port
    httpd = None
    try:
        httpd = http.server.ThreadingHTTPServer(
            ("127.0.0.1", args.port), make_handler(Controller()))
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        print("AK870 control panel already running: %s" % url)
    if httpd is not None:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    proc = open_app_window(url)
    if proc is None:
        print("No Chromium-based browser found (brave/chrome/chromium); "
              "opening the default browser instead.", file=sys.stderr)
        webbrowser.open(url)
        if httpd is None:
            return 0
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    try:
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
    return 0


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #

class ApiError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def make_handler(controller):
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "ak870-linux"

        def log_message(self, fmt, *a):
            if os.environ.get("AK870_DEBUG"):
                super().log_message(fmt, *a)

        def _send(self, code, body, ctype="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def _json_body(self):
            n = int(self.headers.get("Content-Length", "0") or 0)
            if n > 20 * 1024 * 1024:
                raise ApiError("body too large", 413)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                raise ApiError("invalid JSON")

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            path = u.path
            try:
                if path in ("/", "/index.html"):
                    html = (WEB_DIR / "index.html").read_bytes()
                    self._send(200, html, "text/html; charset=utf-8")
                elif path == "/icon.svg":
                    self._send(200, (WEB_DIR / "icon.svg").read_bytes(), "image/svg+xml")
                elif path == "/api/status":
                    self._send(200, controller.status())
                elif path == "/api/layout":
                    self._send(200, controller.layout)
                elif path == "/api/perkey":
                    with controller.device() as d:
                        colors = d.read_perkey()
                    if colors is None:
                        raise ApiError("could not read per-key colours", 502)
                    self._send(200, {"colors": {str(k): list(v) for k, v in colors.items()}})
                elif path == "/api/battery":
                    self._send(200, {"battery": controller.battery()})
                else:
                    raise ApiError("not found", 404)
            except (ApiError, DeviceError, ValueError) as e:
                code = getattr(e, "code", 502)
                self._send(code, {"ok": False, "error": str(e)})
            except Exception as e:  # noqa: BLE001
                self._send(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            path = u.path
            q = urllib.parse.parse_qs(u.query)
            try:
                if path == "/api/lighting":
                    body = self._json_body()
                    mode = int(body.get("mode", 11))
                    rgb = parse_hex_color(body.get("color", "ffff00"))
                    colorful = int(bool(body.get("colorful", 0)))
                    bright = clamp(int(body.get("brightness", 5)), 0, 5)
                    speed = clamp(int(body.get("speed", 3)), 0, 5)
                    direction = clamp(int(body.get("direction", 0)), 0, 3)
                    with controller.device() as d:
                        ok = d.set_lighting(mode, rgb, colorful, bright, speed, direction)
                    if not ok:
                        raise ApiError("lighting command failed", 502)
                    controller.state["light"] = {"mode": mode, "color": rgb_hex(rgb),
                                                 "colorful": colorful, "brightness": bright,
                                                 "speed": speed, "direction": direction}
                    controller.save()
                    self._send(200, {"ok": True})
                elif path == "/api/perkey":
                    body = self._json_body()
                    colors = {}
                    for k, v in (body.get("colors") or {}).items():
                        idx = _resolve_key(controller.layout, k)
                        colors[idx] = v if isinstance(v, (list, tuple)) else parse_hex_color(v)
                    bright = clamp(int(body.get("brightness", 5)), 0, 5)
                    with controller.device() as d:
                        ok = d.set_perkey(colors, bright)
                    if not ok:
                        raise ApiError("per-key command failed", 502)
                    self._send(200, {"ok": True})
                elif path == "/api/keymap":
                    body = self._json_body()
                    layer = body.get("layer", "base")
                    if layer not in ("base", "fn"):
                        raise ApiError("layer must be base or fn")
                    entries = body.get("entries") or {}
                    table = controller.state["keymap"][layer]
                    for k, v in entries.items():
                        idx = _resolve_key(controller.layout, k)
                        table[idx] = action_raw(v)
                    live = {i: e for i, e in enumerate(table) if e != [0, 0, 0, 0]}
                    with controller.device() as d:
                        ok = d.set_keymap(layer, live)
                    if not ok:
                        raise ApiError("keymap upload failed", 502)
                    controller.save()
                    self._send(200, {"ok": True})
                elif path == "/api/keymap/reset":
                    body = self._json_body()
                    layers = body.get("layers") or ["base", "fn"]
                    with controller.device() as d:
                        for layer in layers:
                            if not d.set_keymap(layer, {}):
                                raise ApiError("reset failed", 502)
                            controller.state["keymap"][layer] = empty_layer()
                    controller.save()
                    self._send(200, {"ok": True})
                elif path == "/api/settings":
                    body = self._json_body()
                    kw = dict(
                        no_alttab=int(bool(body.get("no_alttab", 0))),
                        no_altf4=int(bool(body.get("no_altf4", 0))),
                        no_win=int(bool(body.get("no_win", 0))),
                        fn_switch=int(body.get("fn_switch", 0)) & 0xFF,
                        sleep=clamp(int(body.get("sleep", 0)), 0, 3),
                        debounce=clamp(int(body.get("debounce", 1)), 1, 5),
                    )
                    controller.state["settings"] = kw
                    controller.save()
                    with controller.device() as d:
                        ok = d.set_settings(**kw)
                    if not ok:
                        raise ApiError("settings command failed", 502)
                    self._send(200, {"ok": True})
                elif path == "/api/clock":
                    body = self._json_body()
                    slot = int(body.get("slot", 1))
                    with controller.device() as d:
                        ok = d.set_clock(slot)
                    if not ok:
                        raise ApiError("clock sync failed", 502)
                    self._send(200, {"ok": True})
                elif path == "/api/screen":
                    slot = int(q.get("slot", ["1"])[0])
                    fit = q.get("fit", ["contain"])[0]
                    delay = int(q.get("delay", ["100"])[0])
                    n = int(self.headers.get("Content-Length", "0") or 0)
                    if n <= 0:
                        raise ApiError("empty body")
                    if n > 20 * 1024 * 1024:
                        raise ApiError("image too large", 413)
                    data = self.rfile.read(n)
                    import tempfile
                    with tempfile.NamedTemporaryFile(delete=False) as tf:
                        tf.write(data)
                        tmp = tf.name
                    try:
                        scr = controller.layout["screen"]
                        buf, chunks, frames, _ = screen_buffer(
                            [tmp], scr["width"], scr["height"], scr["head"],
                            fit=fit, default_delay=delay, max_frames=scr["maxframes"])
                    finally:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                    with controller.device() as d:
                        ok = d.upload_screen(buf, chunks, slot=slot)
                    if not ok:
                        raise ApiError("screen upload failed", 502)
                    controller.state["screen"] = {"slot": slot, "fit": fit, "delay": delay}
                    controller.save()
                    self._send(200, {"ok": True, "frames": frames, "chunks": chunks})
                elif path == "/api/macro":
                    body = self._json_body()
                    import macro as macro_mod
                    image, packets, _ = macro_mod.build_macro_image(body)
                    with controller.device() as d:
                        ok = d.upload_macro(image, packets)
                    if not ok:
                        raise ApiError("macro upload failed", 502)
                    if isinstance(body.get("macros"), list):
                        controller.state["macros"] = body["macros"][:100]
                    controller.save()
                    self._send(200, {"ok": True, "packets": packets})
                elif path == "/api/state":
                    body = self._json_body()
                    had_profiles = isinstance(body.get("profiles"), list)
                    if had_profiles:
                        profiles = []
                        for i, prof in enumerate(body["profiles"][:64]):
                            if not isinstance(prof, dict):
                                continue
                            profiles.append({
                                "name": str(prof.get("name") or "My Exclusive Config %d" % (i + 1))[:64],
                                "keymap": clean_keymap(prof.get("keymap")),
                            })
                        if not profiles:
                            raise ApiError("profiles must not be empty")
                        controller.state["profiles"] = profiles
                        idx = clamp(int(controller.state.get("profile", 0)), 0, len(profiles) - 1)
                        controller.state["profile"] = idx
                        controller.state["keymap"] = copy.deepcopy(profiles[idx]["keymap"])
                    if "profile" in body:
                        try:
                            idx = clamp(int(body["profile"]), 0,
                                         len(controller.state["profiles"]) - 1)
                        except (TypeError, ValueError):
                            raise ApiError("invalid profile index")
                        old = controller.state.get("profile", 0)
                        if not had_profiles and 0 <= old < len(controller.state["profiles"]):
                            controller.state["profiles"][old]["keymap"] = \
                                copy.deepcopy(controller.state["keymap"])
                        controller.state["profile"] = idx
                        controller.state["keymap"] = copy.deepcopy(
                            controller.state["profiles"][idx]["keymap"])
                    if isinstance(body.get("macros"), list):
                        if len(body["macros"]) > 100:
                            raise ApiError("at most 100 macros")
                        controller.state["macros"] = body["macros"]
                    if isinstance(body.get("user_lights"), list):
                        lights = []
                        for i, item in enumerate(body["user_lights"][:64]):
                            if not isinstance(item, dict):
                                continue
                            lights.append({
                                "name": str(item.get("name") or "Custom Light %d" % (i + 1))[:64],
                                "colors": parse_colors_map(item.get("colors")),
                                "brightness": clamp(int(item.get("brightness", 5)), 0, 5),
                            })
                        if not lights:
                            raise ApiError("user_lights must not be empty")
                        controller.state["user_lights"] = lights
                    if isinstance(body.get("realtime"), list):
                        presets = []
                        for i, item in enumerate(body["realtime"][:64]):
                            if not isinstance(item, dict):
                                continue
                            presets.append({
                                "name": str(item.get("name") or "Real-time Lighting %d" % (i + 1))[:64],
                                "mode": clamp(int(item.get("mode", 0)), 0, len(REALTIME_MODES) - 1),
                                "color": rgb_hex(parse_hex_color(item.get("color", "ff0000"))),
                                "colors": parse_colors_map(item.get("colors")),
                                "brightness": clamp(int(item.get("brightness", 5)), 0, 5),
                            })
                        if not presets:
                            raise ApiError("realtime must not be empty")
                        controller.state["realtime"] = presets
                    if isinstance(body.get("music"), list):
                        presets = []
                        for i, item in enumerate(body["music"][:64]):
                            if not isinstance(item, dict):
                                continue
                            presets.append({
                                "name": str(item.get("name") or "New Music Effect %d" % (i + 1))[:64],
                                "rhythm": str(item.get("rhythm", "Rainbow")),
                                "amplitude": clamp(int(item.get("amplitude", 50)), 0, 100),
                                "background": str(item.get("background", "Off")),
                                "background_brightness": clamp(
                                    int(item.get("background_brightness", 100)), 0, 100),
                            })
                        if not presets:
                            raise ApiError("music must not be empty")
                        controller.state["music"] = presets
                    if isinstance(body.get("prefs"), dict):
                        prefs = controller.state.setdefault("prefs", {})
                        if "language" in body["prefs"]:
                            prefs["language"] = str(body["prefs"]["language"])[:16]
                        if "fn_mode" in body["prefs"]:
                            prefs["fn_mode"] = "toggle" if body["prefs"]["fn_mode"] == "toggle" else "momentary"
                        if "auto_start" in body["prefs"]:
                            enabled = int(bool(body["prefs"]["auto_start"]))
                            prefs["auto_start"] = enabled
                            write_autostart(enabled)
                    controller.save()
                    self._send(200, {"ok": True, "state": controller.state})
                elif path == "/api/profiles/activate":
                    body = self._json_body()
                    profiles = controller.state["profiles"]
                    idx = clamp(int(body.get("index", 0)), 0, len(profiles) - 1)
                    target = clean_keymap(profiles[idx].get("keymap"))
                    with controller.device() as d:
                        for layer in ("base", "fn"):
                            live = {i: e for i, e in enumerate(target[layer])
                                    if e != [0, 0, 0, 0]}
                            if not d.set_keymap(layer, live):
                                raise ApiError("profile keymap upload failed", 502)
                    controller.state["profiles"][controller.state.get("profile", 0)]["keymap"] = \
                        copy.deepcopy(controller.state["keymap"])
                    controller.state["profile"] = idx
                    controller.state["keymap"] = copy.deepcopy(target)
                    controller.save()
                    self._send(200, {"ok": True, "state": controller.state})
                elif path == "/api/screen/decode":
                    fit = q.get("fit", ["contain"])[0]
                    n = int(self.headers.get("Content-Length", "0") or 0)
                    if n <= 0:
                        raise ApiError("empty body")
                    if n > 20 * 1024 * 1024:
                        raise ApiError("image too large", 413)
                    data = self.rfile.read(n)
                    import tempfile
                    with tempfile.NamedTemporaryFile(delete=False) as tf:
                        tf.write(data)
                        tmp = tf.name
                    try:
                        scr = controller.layout["screen"]
                        frames, delays = screen_frames_from_file(
                            tmp, scr["width"], scr["height"], fit=fit,
                            max_frames=scr["maxframes"])
                    except ImportError:
                        raise ApiError("Pillow is required to import images/GIFs", 500)
                    finally:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                    self._send(200, {
                        "ok": True,
                        "width": scr["width"], "height": scr["height"],
                        "frames": [base64.b64encode(fr).decode() for fr in frames],
                        "delays": delays,
                    })
                elif path == "/api/screen/upload":
                    body = self._json_body()
                    slot = int(body.get("slot", 1))
                    scr = controller.layout["screen"]
                    try:
                        raw_frames = [base64.b64decode(fr, validate=True)
                                      for fr in (body.get("frames") or [])]
                    except Exception:
                        raise ApiError("invalid frame data")
                    delays = [int(x) for x in (body.get("delays") or [])]
                    buf, chunks, count, _delays = screen_buffer_from_frames(
                        raw_frames, delays, scr["width"], scr["height"],
                        scr["head"], scr["maxframes"])
                    with controller.device() as d:
                        ok = d.upload_screen(buf, chunks, slot=slot)
                    if not ok:
                        raise ApiError("screen upload failed", 502)
                    controller.state["screen"] = {
                        "slot": slot, "fit": "custom",
                        "delay": delays[0] if delays else 100,
                    }
                    controller.save()
                    self._send(200, {"ok": True, "frames": count, "chunks": chunks})
                elif path == "/api/screen/gif":
                    body = self._json_body()
                    scr = controller.layout["screen"]
                    try:
                        raw_frames = [base64.b64decode(fr, validate=True)
                                      for fr in (body.get("frames") or [])]
                    except Exception:
                        raise ApiError("invalid frame data")
                    delays = [int(x) for x in (body.get("delays") or [])]
                    try:
                        gif = screen_frames_to_gif(raw_frames, delays,
                                                   scr["width"], scr["height"])
                    except ImportError:
                        raise ApiError("Pillow is required to export GIFs", 500)
                    self._send(200, gif, "image/gif")
                elif path == "/api/reset-keys":
                    with controller.device() as d:
                        ok = d.set_keymap("base", {}) and d.set_keymap("fn", {})
                    if not ok:
                        raise ApiError("reset failed", 502)
                    controller.state["keymap"] = {"base": empty_layer(), "fn": empty_layer()}
                    controller.save()
                    self._send(200, {"ok": True})
                elif path == "/api/quit":
                    self._send(200, {"ok": True})
                    threading.Timer(0.25, os._exit, args=(0,)).start()
                else:
                    raise ApiError("not found", 404)
            except (ApiError, DeviceError, ValueError) as e:
                code = getattr(e, "code", 502)
                self._send(code, {"ok": False, "error": str(e)})
            except Exception as e:  # noqa: BLE001
                self._send(500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)})

    return Handler


def start_server(host, port, open_browser=False):
    url = "http://%s:%d/" % (host if host != "0.0.0.0" else "127.0.0.1", port)
    try:
        httpd = http.server.ThreadingHTTPServer((host, port), make_handler(Controller()))
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        print("AK870 control panel already running: %s" % url)
        if open_browser:
            webbrowser.open(url)
        return
    print("AK870 control panel: %s" % url)
    print("press Ctrl+C to stop")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


# --------------------------------------------------------------------------- #
# argument parser
# --------------------------------------------------------------------------- #

def build_parser():
    p = argparse.ArgumentParser(description="AJAZZ AK870 Linux control utility")
    p.add_argument("--dry-run", action="store_true", help="parse/encode but do not touch the keyboard")
    sub = p.add_subparsers(dest="command")

    d = sub.add_parser("detect", help="list HID interfaces and find the AK870")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_detect)

    d = sub.add_parser("light", help="set a lighting effect")
    d.add_argument("--mode", help="effect name or number (default: 11 Rolling)")
    d.add_argument("--color", default="ffff00", help="rrggbb or #rrggbb")
    d.add_argument("--colorful", action="store_true")
    d.add_argument("--brightness", type=int, default=5, choices=range(0, 6))
    d.add_argument("--speed", type=int, default=3, choices=range(0, 6))
    d.add_argument("--direction", type=int, default=0, choices=range(0, 4))
    d.add_argument("--list-effects", action="store_true")
    d.set_defaults(func=cmd_light)

    d = sub.add_parser("perkey", help="set per-key static colours")
    d.add_argument("--colors", help='JSON: {"W":"ff0000","A":"00ff00"}')
    d.add_argument("--from-stdin", action="store_true")
    d.add_argument("--brightness", type=int, default=5, choices=range(0, 6))
    d.set_defaults(func=cmd_perkey)

    d = sub.add_parser("perkey-read", help="read current per-key colours")
    d.add_argument("--json", action="store_true")
    d.set_defaults(func=cmd_perkey_read)

    d = sub.add_parser("remap", help="upload a keymap layer")
    d.add_argument("--layer", choices=["base", "fn"], default="base")
    d.add_argument("--set", action="append", metavar="KEY=ACTION")
    d.add_argument("--json-file", help="JSON object {key: action}")
    d.add_argument("--reset", action="store_true")
    d.set_defaults(func=cmd_remap)

    d = sub.add_parser("settings", help="system settings")
    d.add_argument("--no-alttab", action="store_true")
    d.add_argument("--no-altf4", action="store_true")
    d.add_argument("--no-win", action="store_true")
    d.add_argument("--fn-switch", type=int, default=0, choices=[0, 1])
    d.add_argument("--sleep", type=int, default=0, choices=[0, 1, 2, 3],
                   help="0 never, 1=1min, 2=5min, 3=30min")
    d.add_argument("--debounce", type=int, default=1, choices=[1, 2, 3, 4, 5])
    d.set_defaults(func=cmd_settings)

    d = sub.add_parser("clock", help="sync the LCD clock")
    d.add_argument("--slot", type=int, default=1)
    d.set_defaults(func=cmd_clock)

    d = sub.add_parser("screen", help="upload a PNG/JPG/GIF to the LCD")
    d.add_argument("--image", nargs="+", required=True)
    d.add_argument("--slot", type=int, default=1)
    d.add_argument("--fit", choices=["contain", "cover", "stretch"], default="contain")
    d.add_argument("--delay", type=int, default=100, help="default frame delay ms")
    d.set_defaults(func=cmd_screen)

    d = sub.add_parser("macro", help="upload macros from a JSON file")
    d.add_argument("--json", required=True)
    d.add_argument("--bind", help="key to bind to the first macro")
    d.set_defaults(func=cmd_macro)

    d = sub.add_parser("reset-keys", help="reset both keymap layers to factory")
    d.set_defaults(func=cmd_reset_keys)

    d = sub.add_parser("native", help="open the native GTK4 desktop application")
    d.set_defaults(func=cmd_native)

    d = sub.add_parser("desktop", help="open the control panel in a desktop window")
    d.add_argument("--port", type=int, default=8700)
    d.set_defaults(func=cmd_desktop)

    d = sub.add_parser("gui", help="start the local web control panel")
    d.add_argument("--host", default="127.0.0.1")
    d.add_argument("--port", type=int, default=8700)
    d.add_argument("--open", action="store_true", help="open the browser")
    d.set_defaults(func=cmd_gui)

    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    if not getattr(args, "command", None):
        p.print_help()
        return 0
    if args.command == "light" and args.list_effects:
        for n, name in EFFECTS:
            print("%2d  %s" % (n, name))
        return 0
    try:
        return args.func(args)
    except (DeviceError, ValueError, OSError) as e:
        print("error: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
