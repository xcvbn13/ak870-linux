#!/bin/sh
# Wrapper for the packaged AJAZZ AK870 control panel.
exec /usr/bin/python3 /usr/share/ak870-linux/ak870.py "$@"
