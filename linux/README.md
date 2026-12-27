# linux

shows your spotify track (or an idle clock) on the OLED of the steelseries apex pro gen 3. no SteelSeries software needed, it talks to the keyboard directly. plug it in with the cable, not bluetooth.

extras on linux:
- **discord messages**: sender and message pop up on the keyboard for 6 seconds (works with discord, vesktop, webcord, legcord, through desktop notifications)
- **headset clock**: while music is playing the clock shows on the arctis nova pro wireless base station OLED, and it goes back to normal when the music stops

## setup

```
sudo pacman -S python-pillow playerctl      # or your distro's version of those two
sudo ./install-udev.sh                      # once: lets your user write to the keyboard and base station
python spotify_oled.py
```

```
python spotify_oled.py --demo        fake track, to test the screen without spotify
python spotify_oled.py --install     start at login, and start now
python spotify_oled.py --uninstall   stop it and remove the autostart
```

`--install` makes a systemd user service, logs are in `journalctl --user -u spotify-oled`.

## notes

- the clock turning off after 10 minutes without typing works on GNOME and X11 (`xprintidle`). on Hyprland/Sway there is no way to ask, so the clock stays on there.
- the screen protocols come from [apex-tux](https://github.com/not-jan/apex-tux) (keyboard) and [ggoled](https://github.com/Donimax/ggoled) (headset). thanks to both.
- tested on Arch with Hyprland. other distros should work, the headset part only with the Nova Pro Wireless (`1038:12e0`).
