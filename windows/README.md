# windows

shows your spotify track (or an idle clock) on the OLED of the steelseries apex pro gen 3. needs SteelSeries GG running and the spotify app installed.

```
py -m pip install pillow winrt-runtime winrt-Windows.Media.Control winrt-Windows.Foundation winrt-Windows.Foundation.Collections
py spotify_oled.py
```

```
py spotify_oled.py --demo        fake track, to test the screen without spotify
py spotify_oled.py --install     start with windows, and start now
py spotify_oled.py --uninstall   stop it and remove the autostart
```

in the background it logs to `%LOCALAPPDATA%\spotify_oled.log`.
