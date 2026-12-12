#!/bin/sh
# Build a Debian .deb without dpkg/debhelper (ar + tar only).
# Usage: packaging/build-deb.sh  ->  dist/ajazz-ak870-keyboard-driver_<ver>-1_all.deb
set -e
cd "$(dirname "$0")/.."
pkg=ajazz-ak870-keyboard-driver
ver=$(sed -n 's/^pkgver=//p' PKGBUILD)
rel=1
data="dist/$pkg/data"
ctl="dist/$pkg/control"

rm -rf "dist/$pkg"
mkdir -p "$data/usr/share/$pkg/web" \
  "$data/usr/bin" \
  "$data/usr/share/applications" \
  "$data/usr/share/icons/hicolor/256x256/apps" \
  "$data/usr/share/icons/hicolor/512x512/apps" \
  "$data/usr/lib/udev/rules.d" \
  "$data/usr/share/doc/$pkg" \
  "$ctl"

install -m644 ak870.py ak870_native.py macro.py layout.xml README.md "$data/usr/share/$pkg/"
install -m644 web/index.html web/icon.svg "$data/usr/share/$pkg/web/"
install -m755 packaging/ak870.sh "$data/usr/bin/ak870"
install -m644 "packaging/$pkg.desktop" "$data/usr/share/applications/$pkg.desktop"
install -m644 "packaging/$pkg-256.png" "$data/usr/share/icons/hicolor/256x256/apps/$pkg.png"
install -m644 "packaging/$pkg-512.png" "$data/usr/share/icons/hicolor/512x512/apps/$pkg.png"
install -m644 udev/99-ajazz-ak870.rules "$data/usr/lib/udev/rules.d/"
install -m644 LICENSE "$data/usr/share/doc/$pkg/copyright"

sed "s/__VER__/$ver/" packaging/debian/control > "$ctl/control"
install -m755 packaging/debian/postinst "$ctl/postinst"
install -m644 packaging/debian/triggers "$ctl/triggers"
( cd "$data" && find . -type f -exec md5sum {} + ) > "$ctl/md5sums"

( cd "$ctl" && tar -czf ../control.tar.gz ./control ./postinst ./triggers ./md5sums )
( cd "$data" && tar -cJf ../data.tar.xz . )
printf '2.0\n' > "dist/$pkg/debian-binary"

out="dist/${pkg}_${ver}-${rel}_all.deb"
( cd "dist/$pkg" && ar rD "../../$out" debian-binary control.tar.gz data.tar.xz )
echo "built $out"
