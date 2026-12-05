"""Macro image builder for the AJAZZ AK870 (Sonix wired protocol).

Macro storage image (0xE00 bytes):
  0x000..0x18F  100 x u32 slot offsets (u16 offset, FF FF FF FF if empty)
  0x190..       blocks: u16 event count, 6 zero bytes, then 4-byte events

Event bytes:  [b0 b1 b2 b3]
  key down    [00 00 usage B0]
  key up      [00 00 usage 30]
  mouse down  [00 00 mask  90]
  mouse up    [00 00 mask  10]
  delay       [ms_lo ms_hi 00 50]

The vendor app puts one delay event after every recorded action.  This builder
does the same unless a delay is already present, so a simple JSON spec works.

JSON example:
  {"macros": [
     {"slot": 0, "default_delay": 40, "events": [
        {"type": "text", "text": "Hello"},
        {"type": "key-down", "code": "lctrl"},
        {"type": "key-down", "code": "c"},
        {"type": "key-up", "code": "c"},
        {"type": "key-up", "code": "lctrl"},
        {"type": "delay", "ms": 100}
     ]}
  ]}
"""
from __future__ import annotations

import struct

KEY_DOWN = 0xB0
KEY_UP = 0x30
MOUSE_DOWN = 0x90
MOUSE_UP = 0x10
DELAY = 0x50

MOUSE_MASK = {"left": 1, "right": 2, "middle": 4}

# US layout: character -> (usage, needs_shift)
_TEXT = {}
for _i, _ch in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _TEXT[_ch] = (0x04 + _i, False)
    _TEXT[_ch.upper()] = (0x04 + _i, True)
for _i, _ch in enumerate("1234567890"):
    _TEXT[_ch] = (0x1E + _i, False)
_TEXT.update({
    "!": (0x1E, True), "@": (0x1F, True), "#": (0x20, True), "$": (0x21, True),
    "%": (0x22, True), "^": (0x23, True), "&": (0x24, True), "*": (0x25, True),
    "(": (0x26, True), ")": (0x27, True),
    " ": (0x2C, False), "\n": (0x28, False), "\t": (0x2B, False),
    "-": (0x2D, False), "_": (0x2D, True), "=": (0x2E, False), "+": (0x2E, True),
    "[": (0x2F, False), "{": (0x2F, True), "]": (0x30, False), "}": (0x30, True),
    "\\": (0x31, False), "|": (0x31, True), ";": (0x33, False), ":": (0x33, True),
    "'": (0x34, False), '"': (0x34, True), "`": (0x35, False), "~": (0x35, True),
    ",": (0x36, False), "<": (0x36, True), ".": (0x37, False), ">": (0x37, True),
    "/": (0x38, False), "?": (0x38, True),
})


def _usage(code):
    if isinstance(code, int):
        return code & 0xFF
    s = str(code).strip()
    try:
        return int(s, 0) & 0xFF
    except ValueError:
        pass
    from ak870 import KEY_USAGES  # lazy: avoids a circular import at load time
    u = KEY_USAGES.get(s.lower())
    if u is None:
        raise ValueError("unknown key %r" % code)
    return u


def _delay(ms):
    ms = max(10, min(0xFFFF, int(ms)))
    return bytes([ms & 0xFF, (ms >> 8) & 0xFF, 0x00, DELAY])


def _text_events(text, delay):
    out = []
    for ch in text:
        if ch not in _TEXT:
            raise ValueError("character %r cannot be typed by the built-in US map" % ch)
        usage, shift = _TEXT[ch]
        if shift:
            out.append(bytes([0, 0, 0xE1, KEY_DOWN]))
        out.append(bytes([0, 0, usage, KEY_DOWN]))
        out.append(bytes([0, 0, usage, KEY_UP]))
        if shift:
            out.append(bytes([0, 0, 0xE1, KEY_UP]))
        out.append(_delay(delay))
    return out


def _expand(events, default_delay):
    out = []
    i = 0
    while i < len(events):
        ev = events[i]
        typ = str(ev.get("type", "")).lower()
        if typ == "text":
            out.extend(_text_events(str(ev.get("text", "")), default_delay))
            i += 1
            continue
        if typ == "delay":
            out.append(_delay(ev.get("ms", default_delay)))
            i += 1
            continue
        if typ in ("key", "key-down", "key-up", "down", "up"):
            action = typ.split("-")[-1] if typ.startswith("key-") else (
                "down" if typ == "down" else "up" if typ == "up" else
                str(ev.get("action", "down")).lower())
            out.append(bytes([0, 0, _usage(ev.get("code")), KEY_DOWN if action == "down" else KEY_UP]))
        elif typ in ("mouse", "mouse-down", "mouse-up"):
            action = typ.split("-")[-1] if typ.startswith("mouse-") else (
                str(ev.get("action", "down")).lower())
            mask = MOUSE_MASK.get(str(ev.get("button", "left")).lower())
            if mask is None:
                raise ValueError("unknown mouse button")
            out.append(bytes([0, 0, mask, MOUSE_DOWN if action == "down" else MOUSE_UP]))
        elif typ == "raw":
            out.append(bytes(int(x) & 0xFF for x in ev["bytes"]))
        else:
            raise ValueError("unknown macro event %r" % typ)
        # vendor convention: a delay follows every action
        nxt = events[i + 1] if i + 1 < len(events) else None
        if not (nxt and str(nxt.get("type", "")).lower() == "delay"):
            out.append(_delay(default_delay))
        i += 1
    return out


def build_macro_image(spec):
    """Return (image_bytes, packet_count, {slot: offset})."""
    macros = spec.get("macros") or []
    if not isinstance(macros, list):
        raise ValueError("spec.macros must be a list")
    if len(macros) > 100:
        raise ValueError("at most 100 macros")
    img = bytearray(0xE00)
    for i in range(100):
        img[i * 4:i * 4 + 4] = b"\xFF\xFF\xFF\xFF"
    off = 0x190
    offsets = {}
    for pos, m in enumerate(macros):
        slot = int(m.get("slot", pos))
        if not 0 <= slot < 100:
            raise ValueError("macro slot must be 0..99")
        delay = int(m.get("default_delay", 50))
        events = _expand(m.get("events") or [], delay)
        if not events:
            continue
        block = bytearray()
        block += struct.pack("<H", len(events)) + b"\x00" * 6
        for ev in events:
            block += ev
        if off + len(block) > 0xE00 - 64:
            raise ValueError("macro image too large (limit ~3.5 KB)")
        img[slot * 4:slot * 4 + 2] = struct.pack("<H", off)
        img[slot * 4 + 2:slot * 4 + 4] = b"\x00\x00"
        img[off:off + len(block)] = block
        offsets[slot] = off
        off += len(block)
    total = ((off + 2 + 63) // 64) * 64
    packets = total // 64
    img[total - 2:total] = b"\xAA\x55"
    return bytes(img[:total]), packets, offsets


if __name__ == "__main__":
    import json
    import sys
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    spec = json.loads(raw) if raw.strip() else {
        "macros": [{"slot": 0, "events": [{"type": "text", "text": "Hi"}]}]}
    image, packets, offsets = build_macro_image(spec)
    assert image[-2:] == b"\xAA\x55", "missing end marker"
    assert len(image) == packets * 64
    print("packets=%d offsets=%s first_block=%s" % (packets, offsets, image[0x190:0x1A0].hex()))
