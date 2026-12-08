#!/bin/sh
# Wrapper for the packaged AJAZZ AK870 control panel.
exec /usr/bin/python3 /usr/share/ajazz-ak870-keyboard-driver/ak870.py "$@"
