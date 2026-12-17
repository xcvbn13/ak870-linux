# AJAZZ AK870 RGB Keyboard Driver

Native Linux (CachyOS / Arch) control for the **AJAZZ AK870 / AKM870 MAX**
SONiX 3-mode RGB keyboard, including its 160x96 LCD.

No Wine, no Windows driver, no hidapi. Python 3 stdlib talks to the vendor
HID collections through `/dev/hidraw*`. Pillow is needed only for image/GIF
upload.

Protocol was recovered from the bundled `DeviceDriver.exe` (Beta 1.0.0.2) and
verified against the real keyboard.

## Install

### Fedora (COPR / RPM)

Enable the COPR repository (replace `<fas-user>` with the COPR namespace)
and install:

```bash
sudo dnf copr enable <fas-user>/ajazz-ak870-keyboard-driver
sudo dnf install ajazz-ak870-keyboard-driver
```

Or build the RPM locally (needs `rpm-build` and `curl`):

```bash
packaging/build-rpm.sh
sudo dnf install dist/rpmbuild/RPMS/noarch/ajazz-ak870-keyboard-driver-*.rpm
```

### Debian / Ubuntu (.deb)

Grab `ajazz-ak870-keyboard-driver_*_all.deb` from the [releases
page](https://github.com/xcvbn13/ak870-linux/releases), then:

```bash
sudo apt install ./ajazz-ak870-keyboard-driver_*_all.deb
```

Or build it from this checkout (needs only `tar` + `ar`):

```bash
packaging/build-deb.sh
sudo apt install dist/ajazz-ak870-keyboard-driver_*_all.deb
```

### Arch / CachyOS package

The package is published on the AUR as
[`ajazz-ak870-keyboard-driver`](https://aur.archlinux.org/packages/ajazz-ak870-keyboard-driver):

```bash
yay -S ajazz-ak870-keyboard-driver
# or build the AUR package directly
git clone https://aur.archlinux.org/ajazz-ak870-keyboard-driver.git
cd ajazz-ak870-keyboard-driver && makepkg -si
```

The package installs `ak870`, the native desktop entry (`AJAZZ AK870 RGB
Keyboard Driver` in the app menu), the icon, and the udev rule. `python-pillow`
is an optional dependency, needed only for LCD image/GIF upload. The native UI
needs GTK 4, libadwaita and `python-gobject`, which the package pulls in.

### From this directory

```bash
# grant your user access to the hidraw nodes
sudo cp udev/99-ajazz-ak870.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
# replug the keyboard once

# optional, for screen/GIF uploads
sudo pacman -S python-pillow
```

Run the CLI from this directory, or symlink `ak870.py` into `~/.local/bin`.
The web UI reads `layout.xml` and `web/index.html` relative to `ak870.py`, so
keep the three files together.

## Usage

```bash
python3 ak870.py detect
python3 ak870.py light --mode rolling --color ffff00 --brightness 5 --speed 3
python3 ak870.py light --mode static --color ff0000 --brightness 5
python3 ak870.py light --list-effects
python3 ak870.py perkey --colors '{"W":"ff0000","A":"00ff00","S":"0000ff"}'
python3 ak870.py perkey-read --json
python3 ak870.py remap --set 'CapsLock=combo:ctrl+c' --set 'Q=disabled'
python3 ak870.py remap --layer fn --set 'F1=media:volup'
python3 ak870.py settings --no-win --sleep 2 --debounce 3
python3 ak870.py clock
python3 ak870.py screen --image wallpaper.png --fit cover --slot 1
python3 ak870.py macro --json macros.json --bind F5
python3 ak870.py reset-keys
python3 ak870.py native
python3 ak870.py desktop
python3 ak870.py gui --open
```

`--dry-run` before any command parses and encodes without touching the
keyboard.

### Native desktop app

The app menu launches the native GTK 4 / libadwaita window:

```bash
ak870 native
# or
python3 ak870_native.py
```

It mirrors the vendor app with eight sidebar pages: My Exclusive Config
(profiles, Top/Fn layers, Momentary/Toggle Fn, remap dialog), Macro Manager
(editor, recording within the window, import/export, upload, bind), Lighting
Mode, TFT Screen (160x96 editor, frames, GIF/project import/export, upload,
Time Sync), User Lighting (paint/group select/upload/import/export),
Real-time Lighting, Music Rhythm and System Settings. Keyboard work runs in a
worker thread so the window stays responsive, and errors appear as toasts.

### Browser fallback

`desktop` starts the local server and opens the same UI in a standalone
Chromium-based app window (Brave, Chrome, Chromium, Edge), with a dedicated
profile under `~/.cache/ak870-linux`. Closing the window stops the server.
Set `AK870_BROWSER=google-chrome-stable` to pick a specific browser.

`gui` is the plain browser-tab mode on `127.0.0.1:8700` (no external assets,
no CDN):

```bash
python3 ak870.py gui --open
```

The web UI has the same eight pages and features: profile management and
remapping (key/combo, mouse, wheel, media, consumer, shortcut, macro, text,
multi-key, vendor, raw), Macro Manager, Lighting Mode, TFT editor, User
Lighting, Real-time Lighting, Music Rhythm and System Settings. Click a key in
My Exclusive Config to remap it. Use the `Quit` button in the header in browser
mode.

## Protocol summary

Two wired collections exist on `05ac:024f`:

| Interface | Usage page | Purpose |
|---|---|---|
| `MI_03` | `0xFF13` | 64-byte **feature** reports: commands, config, keymaps |
| `MI_02` | `0xFF68` | 4096-byte **output** reports: LCD frames |

Command frame: 64-byte payload sent with `HIDIOCSFEATURE` as
`[0x00] + payload`. Payload starts `04 <cmd>`. After each command, read the
feature report until `report[4] == 0x01` (ACK); `0xFF` means busy, retry.

Transactions:

| Action | Sequence |
|---|---|
| Lighting | `04 18`, `04 13` (arg8=1), 64-byte light block, `04 02`, `04 F0` |
| Per-key | light block mode `0x80`, then `04 23` (arg8=9), 576-byte table, `04 02`, `04 F0` |
| Keymap | `04 11` (base) or `04 27` (fn) arg8=9, 576-byte table, `04 02` |
| Settings | `04 17` (byte2=1, arg8=1), 64-byte block, `04 02` |
| Clock | `04 28` (arg8=1), 64-byte block, `04 02` |
| LCD | `04 72` (slot, chunk count LE16), N x 4096-byte output reports on `MI_02`, `04 02` |

Light block: `[0]=mode`, `[1..3]=R,G,B`, `[8]=colorful`, `[9]=brightness
0-5`, `[10]=speed 0-5`, `[11]=direction`, `[14..15]=AA 55`. Modes are 0-19
(Off, Static ... Shuttle) plus `0x80` per-key.

Per-key/keymap tables: 576 bytes = 144 entries x 4, `AA 55` at the end.
Per-key entry is `[key_index, R, G, B]`; key indexes come from `layout.xml`.
Keymap entry encodings: `02 mods usage 00` keyboard, `03 lo hi 00` consumer,
`01 01 mask 00` mouse, `06 slot mode repeat` macro, `05 03 00 00` disabled,
`05 02 value 00` vendor function, `07 a b c` multikey.

LCD payload: 256-byte header, `[0]=frame count`, `[1+i]=max(1, delay_ms/2)`;
frames are 160x96 RGB565 little-endian, 30720 bytes each.

## Publishing to GitHub and AUR

Source lives at <https://github.com/xcvbn13/ak870-linux>. Release tags drive
the AUR source tarball and checksum.

For a new release:

```bash
# bump pkgver in PKGBUILD, then
git add -A
git commit -m "AJAZZ AK870 RGB Keyboard Driver X.Y.Z"
git tag vX.Y.Z
git push origin master --tags

# after the tag exists, refresh the checksum
makepkg -g -f -p PKGBUILD
# replace sha256sums=('SKIP')
makepkg --printsrcinfo > .SRCINFO
git add PKGBUILD .SRCINFO
git commit -m "Set source checksum for X.Y.Z"
git push
```

Publish the AUR package (requires an AUR account with your SSH key added):

```bash
git clone ssh://aur@aur.archlinux.org/ajazz-ak870-keyboard-driver.git aur-ajazz-ak870
cp PKGBUILD .SRCINFO ajazz-ak870-keyboard-driver.install aur-ajazz-ak870/
cd aur-ajazz-ak870
git add PKGBUILD .SRCINFO ajazz-ak870-keyboard-driver.install
git commit -m "Initial upload: X.Y.Z"
git push
```

After the push, users install with `yay -S ajazz-ak870-keyboard-driver`. For
later AUR releases, bump `pkgver`, regenerate `.SRCINFO`, commit and push again.

Publish the Fedora COPR package: create a project named
`ajazz-ak870-keyboard-driver` on <https://copr.fedorainfracloud.org>, then add
an SCM build with repository `https://github.com/xcvbn13/ak870-linux`, branch
`master`, and spec `packaging/ajazz-ak870-keyboard-driver.spec`. COPR rebuilds
from the latest commit; for a new release bump `pkgver` in the spec and the
`%changelog` entry, commit and push.

## Caveats

- **2.4 GHz receiver:** some units expose `a8a5:2266` with a 64-byte
  non-feature frame that does not match the documented 32-byte Sonix dongle
  format. `detect` reports it, but full control currently needs USB wired
  mode. `--help` and the GUI say so.
- **Firmware flashing is deliberately omitted.** The vendor uses a separate
  updater; a wrong image bricks the keyboard. Factory Reset is disabled in the
  UI; "Reset Keyboard" only clears remapped keys.
- **Real-time Lighting modes** are mapped to the closest standard firmware
  effects (`Static On` uses per-key colours when keys are painted). The vendor
  app's separate opcodes for these modes are not confirmed, so no blind writes
  are sent.
- **Music Rhythm audio sync is not available on Linux** because it needs
  Windows audio capture. Presets are stored locally and "Apply Fallback"
  maps the rhythm to a standard lighting effect with no audio sync.
- **Macro recording** captures keyboard input while the app window has focus;
  global OS mouse capture is not implemented, so mouse events are inserted in
  the editor. Macros use the documented 0xE00-byte image layout; verify timing
  before relying on one.
- **Open Program / Website** actions are not supported by the keyboard
  firmware and are omitted from the remap palette.
- Per-key colours are quantised by the firmware (e.g. `ff0000` reads back as
  `fc0000`); that is the keyboard, not the tool.
- The clock command also selects LCD slot 1 on this firmware.

## Files

- `ak870.py` - transport, protocol, CLI, local web server
- `ak870_native.py` - native GTK 4 / libadwaita desktop UI
- `macro.py` - macro image builder
- `test_ak870.py` - protocol self-check (`python3 test_ak870.py`)
- `layout.xml` - key indexes and LCD geometry from the vendor app
- `web/index.html` - GUI
- `udev/99-ajazz-ak870.rules` - user access to hidraw
- `PKGBUILD`, `.SRCINFO`, `ak870-linux.install` - Arch/AUR package
- `packaging/` - launcher, desktop entry, icon
