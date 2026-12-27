#!/bin/sh
# Run once with sudo. Installs the udev rule and applies it to the plugged-in keyboard.
set -e
[ "$(id -u)" = 0 ] || { echo "Run with sudo: sudo $0"; exit 1; }
here="$(cd "$(dirname "$0")" && pwd)"
rm -f /etc/udev/rules.d/99-steelseries-apex-oled.rules
install -m 644 "$here/70-steelseries-apex-oled.rules" /etc/udev/rules.d/70-steelseries-apex-oled.rules
udevadm control --reload-rules
udevadm trigger --subsystem-match=hidraw --action=change
echo "Done. If the keyboard is still refused, unplug and replug it."
