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


def test_multikey_and_actions():
    assert ak870.action_multikey([0x04, 0x05]) == [7, 4, 5, 0]
    assert ak870.encode_action_text("multi:a,b,c") == [7, 4, 5, 6]
    assert ak870.decode_action([7, 4, 5, 6]) == {
        "type": "multi", "keys": [4, 5, 6], "text": "Multi: a+b+c"}
    assert ak870.decode_action(ak870.encode_action_text("shortcut:win+d"))["type"] == "key"
    assert ak870.decode_action(ak870.encode_action_text("mouse:right"))["type"] == "mouse"
    assert ak870.decode_action(ak870.encode_action_text("wheel:down"))["type"] == "wheel"
    assert ak870.decode_action(ak870.encode_action_text("macro:2,1,3")) == {
        "type": "macro", "slot": 2, "mode": 1, "repeat": 3,
        "text": "Macro 2 (mode 1, repeat 3)"}

def test_colors_and_state():
    assert ak870.parse_colors_map({"W": "ff0000"}) == {}
    assert ak870.parse_colors_map({"12": "ff0000", "200": "00ff00"}) == {
        "12": [255, 0, 0]}
    st = ak870.default_state()
    km = ak870.default_state()["keymap"]
    km["base"][1] = ak870.action_key(0x29)
    st = ak870.normalize_state(st, {
        "keymap": km,
        "profiles": [{"name": "A", "keymap": km}, {"name": "B", "keymap": {}}],
        "profile": 9,
        "user_lights": [],
        "music": [],
    })
    assert st["profile"] == 1
    assert len(st["profiles"]) == 2 and len(st["keymap"]["base"]) == 144
    assert st["profiles"][1]["keymap"] == st["keymap"]
    assert len(st["user_lights"]) == 1 and len(st["music"]) == 1

def test_screen_frames_roundtrip():
    try:
        from PIL import Image
    except ImportError:
        print("  (Pillow missing, screen frames test skipped)")
        return
    import tempfile, os
    d = tempfile.mkdtemp()
    try:
        a = Image.new("RGB", (160, 96), (255, 0, 0))
        b = Image.new("RGB", (160, 96), (0, 0, 255))
        gif = os.path.join(d, "anim.gif")
        a.save(gif, save_all=True, append_images=[b], duration=[80, 120], loop=0)
        frames, delays = ak870.screen_frames_from_file(gif, 160, 96)
        assert len(frames) == 2 and delays == [80, 120], delays
        buf, chunks, count, out_delays = ak870.screen_buffer_from_frames(
            frames, delays, 160, 96, head_len=256, max_frames=255)
        assert count == 2 and chunks == (256 + 2 * 30720 + 4095) // 4096
        assert buf[0] == 2 and buf[1] == 40 and buf[2] == 60
        assert buf[256:258] == bytes((0x00, 0xF8))
        img = ak870.rgb565_bytes_to_image(frames[0], 160, 96)
        assert img.getpixel((0, 0))[0] >= 240 and img.getpixel((0, 0))[2] <= 8
        out = ak870.screen_frames_to_gif(frames, delays, 160, 96)
        assert out[:6] in (b"GIF87a", b"GIF89a") and len(out) > 50
        with self_image(out, d) as im:
            assert getattr(im, "n_frames", 1) == 2
    finally:
        import shutil
        shutil.rmtree(d, ignore_errors=True)

class self_image:
    def __init__(self, data, directory):
        self.data, self.dir = data, directory
    def __enter__(self):
        from PIL import Image
        import io
        return Image.open(io.BytesIO(self.data))
    def __exit__(self, *args):
        return False

def test_macro_image():
    try:
        import macro
    except ImportError:
        return
    image, packets, offsets = macro.build_macro_image({
        "macros": [{"slot": 0, "default_delay": 10,
                    "events": [{"type": "key-down", "code": "a"},
                               {"type": "key-up", "code": "a"}]}]})
    assert len(image) == packets * 64 and image[-2:] == b"\xAA\x55"
    off = offsets[0]
    assert off == 0x190 and image[off:off + 2] == bytes((4, 0))

def test_http_api_state_and_profiles():
    import base64, contextlib, http.server, json, threading, urllib.request
    class FakeDev:
        def __init__(self):
            self.uploads = []
            self.settings_ok = True
        def set_keymap(self, layer, live):
            self.uploads.append((layer, live))
            return True
        def set_settings(self, **kw):
            return self.settings_ok
        def upload_screen(self, buf, chunks, slot=1):
            return True
        def upload_macro(self, image, packets):
            return True
    class FakeController(ak870.Controller):
        def __init__(self):
            super().__init__(dry=True)
            self.fake = FakeDev()
        @contextlib.contextmanager
        def device(self):
            yield self.fake
    c = FakeController()
    c.state = ak870.default_state()
    km = ak870.default_state()["keymap"]
    km["base"][1] = ak870.action_key(0x29)
    km_c = ak870.default_state()["keymap"]
    km_c["base"][2] = ak870.action_key(0x04)
    c.state["profiles"] = [
        {"name": "A", "keymap": ak870.default_state()["keymap"]},
        {"name": "B", "keymap": km},
        {"name": "C", "keymap": km_c},
    ]
    c.state["profile"] = 1
    c.state["keymap"] = km
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ak870.make_handler(c))
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    def call(path, body=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=data, headers={"Content-Type": ctype} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
    try:
        code, body = call("/api/status")
        assert code == 200 and len(json.loads(body)["state"]["profiles"]) == 3
        # Delete active profile B: C must keep its own keymap.
        code, body = call("/api/state", {"profiles": [
            {"name": "A", "keymap": c.state["profiles"][0]["keymap"]},
            {"name": "C", "keymap": km_c}], "profile": 1})
        assert code == 200, body
        st = json.loads(body)["state"]
        assert st["profile"] == 1 and st["keymap"]["base"][2] == km_c["base"][2]
        assert st["keymap"]["base"][1] == [0, 0, 0, 0]
        code, body = call("/api/profiles/activate", {"index": 1})
        assert code == 200, body
        assert c.fake.uploads and c.fake.uploads[-1] == ("fn", {i: e for i, e in
                       enumerate(km_c["fn"]) if e != [0, 0, 0, 0]})
        # Settings offline path persists locally even if the device write fails.
        c.fake.settings_ok = False
        code, body = call("/api/settings", {"debounce": 4, "sleep": 2})
        assert code == 502
        assert c.state["settings"]["debounce"] == 4 and c.state["settings"]["sleep"] == 2
        # TFT JSON APIs (upload + GIF export).
        try:
            from PIL import Image
        except ImportError:
            return
        import io
        raw = ak870.rgb565_bytes(Image.new("RGB", (160, 96), (255, 0, 0)))
        frames_b64 = [base64.b64encode(raw).decode()]
        code, body = call("/api/screen/upload", {"slot": 1, "frames": frames_b64,
                                                 "delays": [100]})
        assert code == 200 and json.loads(body)["frames"] == 1
        code, body = call("/api/screen/gif", {"frames": frames_b64, "delays": [100]})
        assert code == 200 and body[:6] in (b"GIF87a", b"GIF89a")
    finally:
        httpd.shutdown()
        httpd.server_close()

def test_autostart():
    import os, tempfile, shutil
    from pathlib import Path
    d = tempfile.mkdtemp()
    old = os.environ.get("XDG_CONFIG_HOME")
    try:
        os.environ["XDG_CONFIG_HOME"] = d
        ak870.write_autostart(True)
        path = Path(d) / "autostart" / "ajazz-ak870-keyboard-driver.desktop"
        assert path.exists() and "ak870" in path.read_text()
        ak870.write_autostart(False)
        assert not path.exists()
    finally:
        if old is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = old
        shutil.rmtree(d, ignore_errors=True)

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
