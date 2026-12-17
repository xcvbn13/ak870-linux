"""Self-check for the protocol builders. Run: python3 test_ak870.py"""
import datetime
import ak870


def test_report_sizes():
    # command interface: feature 64 bytes, no report ID
    desc = bytes.fromhex("0613ff0901a101150026ff007508954009028102090391020a00ffb102c0")
    sizes = ak870.report_sizes(desc)
    assert sizes[0]["feature"] == 64, sizes
    assert sizes[0]["in"] == 64 and sizes[0]["out"] == 64, sizes


def test_light_block():
    b = ak870.light_block(11, (255, 255, 0), colorful=1, brightness=4, speed=2, direction=3)
    assert len(b) == 64
    assert b[0] == 11 and b[1:4] == bytes((255, 255, 0))
    assert b[8] == 1 and b[9] == 4 and b[10] == 2 and b[11] == 3
    assert b[14:16] == b"\xAA\x55"
    assert ak870.light_block(0)[14:16] == b"\xAA\x55"


def test_perkey_table():
    t = ak870.perkey_table({39: (255, 0, 0), 56: (0, 255, 0)})
    assert len(t) == 576 and t[574:576] == b"\xAA\x55"
    assert t[39 * 4:39 * 4 + 4] == bytes((39, 255, 0, 0))
    assert t[56 * 4:56 * 4 + 4] == bytes((56, 0, 255, 0))
    assert t[0:4] == b"\x00\x00\x00\x00"


def test_keymap():
    entries = {1: ak870.action_key(0x29),
               2: ak870.action_media("volup"),
               3: ak870.action_disabled()}
    t = ak870.keymap_table(entries)
    assert t[4:8] == bytes((0x02, 0, 0x29, 0))
    assert t[8:12] == bytes((0x03, 0xE9, 0, 0))
    assert t[12:16] == bytes((0x05, 0x03, 0, 0))
    assert t[574:576] == b"\xAA\x55"
    assert ak870.decode_action(ak870.action_key(0x29))["text"] == "esc"
    assert ak870.decode_action(ak870.action_disabled())["type"] == "disabled"
    assert ak870.decode_action([0, 0, 0, 0])["type"] == "default"


def test_parse_actions():
    assert ak870.encode_action_text("combo:ctrl+c") == [0x02, 0x01, 0x06, 0]
    assert ak870.encode_action_text("media:volup") == [0x03, 0xE9, 0, 0]
    assert ak870.encode_action_text("raw:05030000") == [5, 3, 0, 0]
    assert ak870.encode_action_text("key:0x29") == [2, 0, 0x29, 0]


def test_clock_block():
    now = datetime.datetime(2026, 12, 5, 19, 48, 46)  # Saturday
    b = ak870.clock_block(1, now)
    assert b[1] == 1 and b[2] == 0x5A
    assert b[3:9] == bytes((26, 12, 5, 19, 48, 46))
    assert b[10] == (now.weekday() + 1) % 7
    assert b[62:64] == b"\xAA\x55"


def test_screen_buffer():
    try:
        from PIL import Image
    except ImportError:
        print("  (Pillow missing, screen test skipped)")
        return
    img = Image.new("RGB", (160, 96), (255, 0, 0))
    # screen_buffer takes paths; write a temporary PNG
    import tempfile, os
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        img.save(path)
        buf, chunks, frames, delays = ak870.screen_buffer([path], 160, 96)
    finally:
        os.unlink(path)
    assert frames == 1
    assert len(buf) == chunks * 4096
    assert buf[0] == 1
    assert chunks == (256 + 30720 + 4095) // 4096
    # first pixel is red -> F800 in little-endian RGB565
    assert buf[256:258] == bytes((0x00, 0xF8)), buf[256:258].hex()


def test_battery_level():
    assert ak870.battery_level(0) is None
    assert ak870.battery_level(None) is None
    assert ak870.battery_level(0xFF) == 100
    assert ak870.battery_level(85) == 85
    assert ak870.battery_level(150) == 100

if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all checks passed")
