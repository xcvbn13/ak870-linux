#!/bin/sh
# Build the Fedora RPM locally. Needs rpmbuild (Fedora: sudo dnf install rpm-build)
# Usage: packaging/build-rpm.sh  ->  dist/rpmbuild/RPMS/noarch/*.rpm
set -e
cd "$(dirname "$0")/.."
pkg=ajazz-ak870-keyboard-driver
ver=$(sed -n 's/^pkgver=//p' PKGBUILD)

if ! command -v rpmbuild >/dev/null 2>&1; then
  echo "rpmbuild not found. On Fedora: sudo dnf install rpm-build" >&2
  exit 1
fi

top="$PWD/dist/rpmbuild"
mkdir -p "$top/BUILD" "$top/BUILDROOT" "$top/RPMS" "$top/SOURCES" "$top/SPECS" "$top/SRPMS"
src="$top/SOURCES/v$ver.tar.gz"
if [ ! -f "$src" ]; then
  curl -fsSL "https://github.com/xcvbn13/ak870-linux/archive/refs/tags/v$ver.tar.gz" -o "$src"
fi
cp packaging/$pkg.spec "$top/SPECS/"
rpmbuild -ba --define "_topdir $top" "$top/SPECS/$pkg.spec"
