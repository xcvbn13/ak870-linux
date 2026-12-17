%global _description %{expand:
AJAZZ AK870 RGB Keyboard Driver — control panel for the AJAZZ AK870 /
AKM870 MAX keyboard and LCD: lighting, per-key RGB, remaps, system settings
and the 160x96 LCD.}

Name:           ajazz-ak870-keyboard-driver
Version:        1.0.5
Release:        1%{?dist}
Summary:        AJAZZ AK870 RGB Keyboard Driver
License:        MIT
URL:            https://github.com/xcvbn13/ak870-linux
Source0:        %{url}/archive/refs/tags/v%{version}.tar.gz
BuildArch:      noarch
BuildRequires:  python3

Requires:       python3
Requires:       python3-gobject
Requires:       gtk4
Requires:       libadwaita
Recommends:     python3-pillow
Suggests:       chromium

%description
%{_description}

%prep
%autosetup -n ak870-linux-%{version}

%check
python3 test_ak870.py

%install
install -d %{buildroot}%{_datadir}/%{name}/web \
  %{buildroot}%{_bindir} \
  %{buildroot}%{_datadir}/applications \
  %{buildroot}%{_datadir}/icons/hicolor/256x256/apps \
  %{buildroot}%{_datadir}/icons/hicolor/512x512/apps \
  %{buildroot}%{_prefix}/lib/udev/rules.d

install -m644 ak870.py ak870_native.py macro.py layout.xml %{buildroot}%{_datadir}/%{name}/
install -m644 web/index.html web/icon.svg %{buildroot}%{_datadir}/%{name}/web/
install -m755 packaging/ak870.sh %{buildroot}%{_bindir}/ak870
install -m644 packaging/%{name}.desktop %{buildroot}%{_datadir}/applications/
install -m644 packaging/%{name}-256.png %{buildroot}%{_datadir}/icons/hicolor/256x256/apps/%{name}.png
install -m644 packaging/%{name}-512.png %{buildroot}%{_datadir}/icons/hicolor/512x512/apps/%{name}.png
install -m644 udev/99-ajazz-ak870.rules %{buildroot}%{_prefix}/lib/udev/rules.d/

%post
/usr/bin/udevadm control --reload-rules >/dev/null 2>&1 || :
/usr/bin/udevadm trigger --subsystem-match=hidraw >/dev/null 2>&1 || :

%files
%license LICENSE
%doc README.md
%{_bindir}/ak870
%{_datadir}/%{name}/
%{_datadir}/applications/%{name}.desktop
%{_datadir}/icons/hicolor/256x256/apps/%{name}.png
%{_datadir}/icons/hicolor/512x512/apps/%{name}.png
%{_prefix}/lib/udev/rules.d/99-ajazz-ak870.rules

%changelog
* Thu Dec 17 2026 Imamyr <imamyabunaiya13@gmail.com> - 1.0.5-1
- Revert UI overhaul to previous stable interface

* Thu Dec 17 2026 Imamyr <imamyabunaiya13@gmail.com> - 1.0.4-1
- Vendor-style eight-page native and web UI overhaul

* Tue Dec 08 2026 Imamyr <imamyabunaiya13@gmail.com> - 1.0.3-1
- Initial Fedora package
