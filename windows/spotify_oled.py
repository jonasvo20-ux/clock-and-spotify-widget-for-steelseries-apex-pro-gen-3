"""Show the current Spotify track, or a clock, on a SteelSeries OLED keyboard (Windows).

Reads the track from Windows' own media controls and sends 128x40 frames to
SteelSeries GG's local GameSense API. No Spotify login or API key.

Setup:  py -m pip install pillow winrt-runtime winrt-Windows.Media.Control winrt-Windows.Foundation winrt-Windows.Foundation.Collections
Run:    py spotify_oled.py
Test:   py spotify_oled.py --demo        (fake track, does not need Spotify)
Auto:   py spotify_oled.py --install     (start with Windows, and start now)
Undo:   py spotify_oled.py --uninstall   (stop it and remove the autostart)

In the background it logs to %LOCALAPPDATA%\\spotify_oled.log
"""
import argparse
import asyncio
import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 128, 40
FPS = 8
SCROLL_PX_PER_SEC = 24
SCROLL_GAP = 24
SCROLL_HOLD_SEC = 1.5
PAUSED_VISIBLE_SEC = 5  # then the clock takes over
CLOCK_WHEN_IDLE = True  # False gives the keyboard its normal screen back instead
CLOCK_OFF_AFTER_SEC = 600  # no typing or mouse for this long: clock off, saves the OLED
CONTROL_PORT = 47653  # local only: prevents two copies, and lets --uninstall stop it
RUN_KEY, RUN_NAME = r"Software\Microsoft\Windows\CurrentVersion\Run", "SpotifyOLED"
GAME, EVENT = "SPOTIFY_OLED", "NOW_PLAYING"


@dataclass
class Track:
    title: str
    artist: str
    position: float
    duration: float
    playing: bool


# ---------- drawing ----------

def load_font(size, bold=False):
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in (("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(str(fonts / name), size)
        except OSError:
            pass
    return ImageFont.load_default(size)


TITLE_FONT, SMALL_FONT = load_font(14, bold=True), load_font(11)
CLOCK_FONT = load_font(28, bold=True)


def clock(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def draw_scrolling(draw, y, text, font, elapsed):
    width = int(draw.textlength(text, font=font))
    if width <= WIDTH:
        draw.text((0, y), text, font=font, fill=1)
        return
    loop = width + SCROLL_GAP
    cycle = SCROLL_HOLD_SEC + loop / SCROLL_PX_PER_SEC
    moving = max(0.0, elapsed % cycle - SCROLL_HOLD_SEC)
    x = -int(moving * SCROLL_PX_PER_SEC)
    draw.text((x, y), text, font=font, fill=1)
    draw.text((x + loop, y), text, font=font, fill=1)


def render(track, elapsed):
    image = Image.new("1", (WIDTH, HEIGHT), 0)
    draw = ImageDraw.Draw(image)
    draw.fontmode = "1"
    draw_scrolling(draw, -2, track.title, TITLE_FONT, elapsed)
    draw_scrolling(draw, 14, track.artist, SMALL_FONT, elapsed)

    if track.playing:
        draw.polygon([(0, 31), (0, 39), (6, 35)], fill=1)
    else:
        draw.rectangle((0, 31, 2, 39), fill=1)
        draw.rectangle((5, 31, 7, 39), fill=1)

    if track.duration > 0:
        label = clock(track.position)
        label_x = WIDTH - int(draw.textlength(label, font=SMALL_FONT)) - 1
        draw.text((label_x, 34), label, font=SMALL_FONT, fill=1, anchor="lm")
        left, right = 12, label_x - 5
        draw.rectangle((left, 33, right, 37), outline=1)
        done = min(1.0, max(0.0, track.position / track.duration))
        draw.rectangle((left, 33, left + int((right - left) * done), 37), fill=1)
    return image


def render_clock(when):
    image = Image.new("1", (WIDTH, HEIGHT), 0)
    draw = ImageDraw.Draw(image)
    draw.fontmode = "1"
    # Move a few pixels every minute so the digits do not burn in.
    shift = (when.hour * 60 + when.minute) % 9 - 4
    x = WIDTH // 2 + shift
    draw.text((x, 13), when.strftime("%H:%M"), font=CLOCK_FONT, fill=1, anchor="mm")
    draw.text((x, 33), f"{when:%a} {when.day} {when:%b}", font=SMALL_FONT, fill=1, anchor="mm")
    return image


# ---------- SteelSeries GG ----------

class GameSense:
    def __init__(self):
        self.address = None
        self.counter = 0

    def _post(self, endpoint, payload):
        request = urllib.request.Request(
            f"http://{self.address}/{endpoint}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            response.read()

    def connect(self):
        # GG picks a new port every time it starts, so always re-read this file.
        props = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
                     "SteelSeries", "SteelSeries Engine 3", "coreProps.json")
        self.address = json.loads(props.read_text(encoding="utf-8"))["address"]
        self._post("game_metadata", {
            "game": GAME,
            "game_display_name": "Spotify OLED",
            "developer": "Jonas",
            "deinitialize_timer_length_ms": 5000,
        })
        self._post("bind_game_event", {
            "game": GAME,
            "event": EVENT,
            "value_optional": True,
            "handlers": [{
                "device-type": "screened-128x40",
                "zone": "one",
                "mode": "screen",
                "datas": [{
                    "has-text": False,
                    "image-data": [0] * (WIDTH * HEIGHT // 8),
                    "length-millis": 2000,
                }],
            }],
        })

    def show(self, image):
        if self.address is None:
            self.connect()
            print(f"Connected to SteelSeries GG at {self.address}")
        self.counter = self.counter % 100 + 1
        self._post("game_event", {
            "game": GAME,
            "event": EVENT,
            "data": {
                "value": self.counter,
                "frame": {"image-data-128x40": list(image.tobytes())},
            },
        })


# ---------- Windows media controls ----------

class SpotifyReader:
    def __init__(self):
        self.manager = None

    async def read(self):
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )
        if self.manager is None:
            self.manager = await Manager.request_async()
        for session in self.manager.get_sessions():
            if "spotify" not in session.source_app_user_model_id.lower():
                continue
            info = await session.try_get_media_properties_async()
            if not info or not info.title:
                return None
            timeline = session.get_timeline_properties()
            playing = session.get_playback_info().playback_status == Status.PLAYING
            position = timeline.position.total_seconds()
            duration = timeline.end_time.total_seconds()
            if playing and duration > 0:
                # Windows only updates the position now and then; fill the gap.
                age = (datetime.now(timezone.utc) - timeline.last_updated_time).total_seconds()
                if 0 <= age <= duration:
                    position = min(duration, position + age)
            return Track(info.title, info.artist or "", position, duration, playing)
        return None


class DemoReader:
    def __init__(self):
        self.start = time.monotonic()

    async def read(self):
        position = (time.monotonic() - self.start) % 200
        return Track("A Demo Song With a Very Long Title", "The Creamy Keyboards", position, 200, True)


# ---------- autostart and single copy ----------

def seconds_since_input():
    if sys.platform != "win32":
        return 0

    class LastInput(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint), ("tick", ctypes.c_uint)]

    info = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0
    now = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
    return ((now - info.tick) & 0xFFFFFFFF) / 1000


def claim_single_copy():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        server.bind(("127.0.0.1", CONTROL_PORT))
    except OSError:
        raise SystemExit("Already running. Stop it first: Ctrl+C in its terminal, or --uninstall.")

    def wait_for_stop():
        while True:
            try:
                if server.recv(64) == b"spotify-oled-stop":
                    os._exit(0)
            except OSError:
                pass

    threading.Thread(target=wait_for_stop, daemon=True).start()


def stop_running_copy():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.sendto(b"spotify-oled-stop", ("127.0.0.1", CONTROL_PORT))
    time.sleep(1)


def install():
    import winreg
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        raise SystemExit(f"Could not find {pythonw}, so autostart was not set up.")
    command = [str(pythonw), str(Path(__file__).resolve())]
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(command))
    stop_running_copy()
    subprocess.Popen(command, creationflags=subprocess.DETACHED_PROCESS, close_fds=True)
    print("Done. It is running now and will start with Windows. You can close this window.")


def uninstall():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)
    except FileNotFoundError:
        pass
    stop_running_copy()
    print("Stopped, and removed from autostart.")


# ---------- main loop ----------

async def run(reader):
    gg = GameSense()
    track, track_key = None, None
    read_at = started = last_playing = 0.0
    last_error = None
    print("Running. Press Ctrl+C to stop.")
    while True:
        now = time.monotonic()
        pause = 1 / FPS
        try:
            if now - read_at >= 1:
                track, read_at = await reader.read(), now
                key = (track.title, track.artist) if track else None
                if key != track_key:
                    track_key, started = key, now
                    if track:
                        print(f"Now playing: {track.artist} - {track.title}")
            if track and track.playing:
                last_playing = now
            if track and (track.playing or (last_playing and now - last_playing < PAUSED_VISIBLE_SEC)):
                live = Track(**vars(track))
                if live.playing:
                    live.position += now - read_at
                await asyncio.to_thread(gg.show, render(live, now - started))
            else:
                pause = 1
                if CLOCK_WHEN_IDLE and seconds_since_input() < CLOCK_OFF_AFTER_SEC:
                    await asyncio.to_thread(gg.show, render_clock(datetime.now()))
            last_error = None
        except ImportError:
            raise SystemExit("Missing packages. Run the pip command at the top of this file.")
        except (OSError, KeyError, ValueError) as error:
            # GG closed, restarted or refused: report once, then keep retrying.
            detail = ""
            if isinstance(error, urllib.error.HTTPError):
                detail = " " + error.read().decode(errors="replace")
            message = f"{error}{detail}"
            if message != last_error:
                print(f"Problem, retrying: {message}\nIs SteelSeries GG running?")
                last_error = message
            gg.address = None
            if isinstance(reader, SpotifyReader):
                reader.manager = None
            await asyncio.sleep(3)
        await asyncio.sleep(max(0.0, pause - (time.monotonic() - now)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Spotify now playing on a SteelSeries OLED")
    parser.add_argument("--demo", action="store_true", help="show a fake track to test the screen")
    parser.add_argument("--install", action="store_true", help="start with Windows, and start now")
    parser.add_argument("--uninstall", action="store_true", help="stop it and remove the autostart")
    args = parser.parse_args()
    if args.install or args.uninstall:
        install() if args.install else uninstall()
        sys.exit()
    if sys.stdout is None:  # started by pythonw, so there is no window to print to
        log = Path(os.environ.get("LOCALAPPDATA", "."), "spotify_oled.log")
        sys.stdout = sys.stderr = open(log, "w", encoding="utf-8", buffering=1)
    claim_single_copy()
    try:
        asyncio.run(run(DemoReader() if args.demo else SpotifyReader()))
    except KeyboardInterrupt:
        print("\nStopped.")
