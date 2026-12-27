"""Show Spotify, a clock and Discord messages on a SteelSeries Apex Pro Gen 3 OLED (Linux).

Reads the track over MPRIS (playerctl) and writes frames straight to the keyboard's
hidraw interface. No SteelSeries software, no Spotify login or API key.
While music plays, the clock goes on the Arctis Nova Pro Wireless base station OLED.

Setup:  pacman -S python-pillow playerctl   (or your distro's equivalent)
        sudo ./install-udev.sh               (once: lets your user write to the keyboard)
Run:    python spotify_oled.py
Test:   python spotify_oled.py --demo        (fake track, does not need Spotify)
Auto:   python spotify_oled.py --install     (start at login, and start now)
Undo:   python spotify_oled.py --uninstall   (stop it and remove the autostart)

In the background it logs to the journal:  journalctl --user -u spotify-oled
"""
import argparse
import asyncio
import json
import os
import re
import signal
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 128, 40
FPS = 8
SCROLL_PX_PER_SEC = 24
SCROLL_GAP = 24
SCROLL_HOLD_SEC = 1.5
PAUSED_VISIBLE_SEC = 5  # then the clock takes over
CLOCK_WHEN_IDLE = True  # False blanks the keyboard screen instead
CLOCK_OFF_AFTER_SEC = 600  # no typing or mouse for this long: clock off, saves the OLED
CONTROL_PORT = 47653  # local only: prevents two copies, and lets --uninstall stop it
SERVICE_NAME = "spotify-oled.service"  # Linux autostart: a systemd user service
STEELSERIES_VID = 0x1038
NOTICE_SEC = 6  # how long a Discord notification stays on the keyboard OLED
NOTICE_APPS = ("discord", "vesktop", "webcord", "legcord")  # notification app names to show
HEADSET_W, HEADSET_H = 128, 64  # Arctis Nova Pro base station OLED
HEADSET_REDRAW_SEC = 2


@dataclass
class Track:
    title: str
    artist: str
    position: float
    duration: float
    playing: bool


# ---------- drawing ----------

def font_candidates(bold):
    found = []
    if shutil.which("fc-match"):
        for family in ("Noto Sans", "DejaVu Sans", "sans"):
            result = subprocess.run(["fc-match", "-f", "%{file}", f"{family}:{'bold' if bold else 'regular'}"],
                                    capture_output=True, text=True)
            if result.returncode == 0 and result.stdout:
                found.append(Path(result.stdout))
    found.append(Path("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"))  # PIL also searches the system font dirs
    return found


def load_font(size, bold=False):
    for path in font_candidates(bold):
        try:
            return ImageFont.truetype(str(path), size)
        except OSError:
            pass
    return ImageFont.load_default(size)


TITLE_FONT, SMALL_FONT = load_font(14, bold=True), load_font(11)
CLOCK_FONT = load_font(28, bold=True)
HEADSET_CLOCK_FONT, HEADSET_DATE_FONT = load_font(40, bold=True), load_font(13)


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


@dataclass
class Notice:
    app: str
    title: str
    body: str
    shown_at: float


def render_notice(notice, elapsed):
    image = Image.new("1", (WIDTH, HEIGHT), 0)
    draw = ImageDraw.Draw(image)
    draw.fontmode = "1"
    draw_scrolling(draw, -2, notice.title, TITLE_FONT, elapsed)
    lines = wrap_two_lines(draw, notice.body, SMALL_FONT)
    if lines:
        for i, line in enumerate(lines):
            draw.text((0, 14 + i * 13), line, font=SMALL_FONT, fill=1)
    else:  # too long for two lines: scroll it on one
        draw_scrolling(draw, 14, notice.body, SMALL_FONT, elapsed)
    return image


def wrap_two_lines(draw, text, font):
    """Word-wrap into at most two lines that fit the screen, or None if it will not fit."""
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= WIDTH:
            line = trial
        elif not line or len(lines) == 1:
            return None  # a single word too wide, or a third line needed
        else:
            lines.append(line)
            line = word
    lines.append(line)
    return lines if line and draw.textlength(line, font=font) <= WIDTH else None


def render_headset_clock(when):
    image = Image.new("1", (HEADSET_W, HEADSET_H), 0)
    draw = ImageDraw.Draw(image)
    draw.fontmode = "1"
    shift = (when.hour * 60 + when.minute) % 9 - 4  # a few pixels every minute, against burn-in
    x = HEADSET_W // 2 + shift
    draw.text((x, 25), when.strftime("%H:%M"), font=HEADSET_CLOCK_FONT, fill=1, anchor="mm")
    draw.text((x, 54), f"{when:%a} {when.day} {when:%b}", font=HEADSET_DATE_FONT, fill=1, anchor="mm")
    return image


# ---------- Linux: straight to the hardware over hidraw ----------

class HidScreen:
    """Plumbing for a SteelSeries OLED that takes HID feature reports."""
    LABEL, PIDS, INTERFACE = "", (), 0

    def __init__(self):
        self.fd = None

    @classmethod
    def find(cls):
        for node in sorted(Path("/sys/class/hidraw").glob("hidraw*")):
            try:
                device = (node / "device").resolve()
                ids = next(line for line in (device / "uevent").read_text().splitlines() if line.startswith("HID_ID="))
                _, vid, pid = ids.split("=")[1].split(":")
                interface = int((device.parent / "bInterfaceNumber").read_text())
            except (OSError, StopIteration, ValueError):
                continue
            if int(vid, 16) == STEELSERIES_VID and int(pid, 16) in cls.PIDS and interface == cls.INTERFACE:
                return Path("/dev") / node.name
        raise OSError(f"{cls.LABEL} not found. Is it plugged in (wired, not Bluetooth)?")

    def connect(self):
        path = self.find()
        try:
            self.fd = os.open(path, os.O_RDWR)
        except PermissionError:
            raise OSError(f"No permission for {path}. Run once: sudo ./install-udev.sh") from None
        print(f"Connected to {self.LABEL} at {path}")

    def reset(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None

    def send_feature(self, report):
        import fcntl
        if self.fd is None:
            self.connect()
        # HIDIOCSFEATURE(len) = _IOC(_IOC_WRITE | _IOC_READ, 'H', 0x06, len)
        fcntl.ioctl(self.fd, (3 << 30) | (len(report) << 16) | (ord("H") << 8) | 0x06, bytes(report))


class HidOled(HidScreen):
    """Apex Pro Gen 3 OLED. One 642-byte feature report: 0x61, then 5 pages of 128
    bytes (SSD1306 layout, bit 0 = top row of the page), then a zero byte.
    Protocol as used by apex-tux (github.com/not-jan/apex-tux)."""
    LABEL, PIDS, INTERFACE = "keyboard", (0x1640,), 1

    def __init__(self):
        super().__init__()
        self.is_blank = False

    @staticmethod
    def encode(image):
        pixels = image.load()
        report = bytearray(642)
        report[0] = 0x61
        for page in range(HEIGHT // 8):
            for x in range(WIDTH):
                report[1 + page * WIDTH + x] = sum(
                    1 << bit for bit in range(8) if pixels[x, page * 8 + bit]
                )
        return report

    def show(self, image):
        self.send_feature(self.encode(image))
        self.is_blank = False

    def blank(self):
        # No GG here to give the screen back, so a still frame would burn in.
        if not self.is_blank:
            self.send_feature(self.encode(Image.new("1", (WIDTH, HEIGHT), 0)))
            self.is_blank = True


class HeadsetOled(HidScreen):
    """Arctis Nova Pro Wireless base station, 128x64 OLED. Feature reports of 1024
    bytes: 0x06, 0x93, x, y, width, height, then pixel columns (8 bytes per 64-pixel
    column, bit 0 = top). Wider than 64 pixels is sent in strips. Report 0x95 gives
    the screen back to the base station. Protocol as used by ggoled
    (github.com/Donimax/ggoled)."""
    LABEL, PIDS, INTERFACE = "headset", (0x12e0,), 4

    def __init__(self):
        super().__init__()
        self.drawn = False
        self.last_draw = 0.0
        self.retry_at = 0.0

    @staticmethod
    def encode(image):
        pixels = image.load()
        reports = []
        for x0 in range(0, HEADSET_W, 64):
            report = bytearray(1024)
            report[:6] = (0x06, 0x93, x0, 0, 64, HEADSET_H)
            for x in range(64):
                for page in range(HEADSET_H // 8):
                    report[6 + x * (HEADSET_H // 8) + page] = sum(
                        1 << bit for bit in range(8) if pixels[x0 + x, page * 8 + bit]
                    )
            reports.append(report)
        return reports

    def show_clock(self, when):
        now = time.monotonic()
        if self.drawn and now - self.last_draw < HEADSET_REDRAW_SEC:
            return
        for report in self.encode(render_headset_clock(when)):
            self.send_feature(report)
        self.drawn, self.last_draw = True, now

    def release(self):
        if not self.drawn:
            return
        self.drawn = False
        if self.fd is None:
            self.connect()
        os.write(self.fd, bytes([0x06, 0x95]) + bytes(62))


# ---------- Discord notifications (Linux) ----------

class NoticeBox:
    current = None


async def watch_notifications(box):
    """Listens to desktop notifications on the session bus (busctl monitor),
    and keeps the latest one from a Discord client."""
    while True:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                "busctl", "--user", "monitor", "--json=short", "org.freedesktop.Notifications",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1 << 24,
            )
            async for line in process.stdout:
                try:
                    message = json.loads(line)
                    if message.get("type") != "method_call" or message.get("member") != "Notify":
                        continue
                    app, _, _, title, body = message["payload"]["data"][:5]
                except (ValueError, KeyError, TypeError):
                    continue
                if any(name in app.lower() for name in NOTICE_APPS):
                    body = re.sub(r"<[^>]+>", "", body).replace("\n", " ")
                    box.current = Notice("discord", title, body, time.monotonic())
        except OSError:
            pass
        finally:
            if process and process.returncode is None:
                process.kill()
        await asyncio.sleep(5)


# ---------- Spotify ----------

class MprisReader:
    """Spotify through MPRIS, via playerctl. Needs no login; works for the
    native app and for Flatpak/Snap builds."""
    FORMAT = "{{status}}\t{{position}}\t{{mpris:length}}\t{{artist}}\t{{title}}"

    def reset(self):
        pass

    async def read(self):
        if shutil.which("playerctl") is None:
            raise SystemExit("playerctl not found. Install it (pacman -S playerctl).")
        process = await asyncio.create_subprocess_exec(
            "playerctl", "--player=spotify,spotify_player,spotifyd", "metadata", "--format", self.FORMAT,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await process.communicate()
        if process.returncode != 0:  # no Spotify running
            return None
        status, position, length, artist, title = out.decode(errors="replace").rstrip("\n").split("\t", 4)
        if not title or status not in ("Playing", "Paused"):
            return None
        # MPRIS counts in microseconds. A missing position comes through as an empty string.
        return Track(title, artist, int(position or 0) / 1e6, int(length or 0) / 1e6, status == "Playing")


class DemoReader:
    def reset(self):
        pass

    def __init__(self):
        self.start = time.monotonic()

    async def read(self):
        position = (time.monotonic() - self.start) % 200
        return Track("A Demo Song With a Very Long Title", "The Creamy Keyboards", position, 200, True)


# ---------- autostart and single copy ----------

def seconds_since_input():
    """GNOME/Mutter and X11 can tell us. On Hyprland/Sway there is no query, so
    this returns 0 and the clock simply stays on."""
    commands = [
        (["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
          "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
          "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"], lambda out: int(out.split()[-1].strip(",)")) / 1000),
        (["xprintidle"], lambda out: int(out) / 1000),
    ]
    for command, parse in commands:
        if shutil.which(command[0]) is None:
            continue
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=1)
            if result.returncode == 0:
                return parse(result.stdout.strip())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return 0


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


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args], check=False)


def install():
    unit = Path.home() / ".config/systemd/user" / SERVICE_NAME
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(
        "[Unit]\nDescription=Spotify and clock on the SteelSeries OLED\n\n"
        f"[Service]\nEnvironment=PYTHONUNBUFFERED=1\nExecStart={sys.executable} {Path(__file__).resolve()}\nRestart=on-failure\nRestartSec=5\n\n"
        "[Install]\nWantedBy=default.target\n"
    )
    systemctl("daemon-reload")
    systemctl("enable", "--now", SERVICE_NAME)
    print(f"Done. It is running now and will start at login. Logs: journalctl --user -u {SERVICE_NAME}")


def uninstall():
    systemctl("disable", "--now", SERVICE_NAME)
    (Path.home() / ".config/systemd/user" / SERVICE_NAME).unlink(missing_ok=True)
    systemctl("daemon-reload")
    print("Stopped, and removed from autostart.")


# ---------- main loop ----------

async def run(reader):
    gg, headset, notices = HidOled(), HeadsetOled(), NoticeBox()
    # systemctl stop sends SIGTERM: unwind, so the screens are handed back below.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    watcher = asyncio.create_task(watch_notifications(notices))
    try:
        await run_loop(reader, gg, headset, notices)
    finally:
        watcher.cancel()
        for cleanup in (headset.release, gg.blank):
            try:
                cleanup()
            except OSError:
                pass


async def update_headset(headset, music_playing):
    """The clock goes on the headset base station while music plays. A missing
    headset never disturbs the keyboard: it is reported once and retried."""
    if time.monotonic() < headset.retry_at:
        return
    try:
        if music_playing:
            await asyncio.to_thread(headset.show_clock, datetime.now())
        else:
            await asyncio.to_thread(headset.release)
    except OSError as error:
        if getattr(headset, "last_error", None) != str(error):
            print(f"Headset problem, retrying: {error}")
            headset.last_error = str(error)
        headset.reset()
        headset.retry_at = time.monotonic() + 10


async def run_loop(reader, gg, headset, notices):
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
            notice = notices.current
            if notice and now - notice.shown_at < NOTICE_SEC:
                await asyncio.to_thread(gg.show, render_notice(notice, now - notice.shown_at))
            elif track and (track.playing or (last_playing and now - last_playing < PAUSED_VISIBLE_SEC)):
                live = Track(**vars(track))
                if live.playing:
                    live.position += now - read_at
                await asyncio.to_thread(gg.show, render(live, now - started))
            else:
                pause = 1
                if CLOCK_WHEN_IDLE and seconds_since_input() < CLOCK_OFF_AFTER_SEC:
                    await asyncio.to_thread(gg.show, render_clock(datetime.now()))
                else:
                    await asyncio.to_thread(gg.blank)
            last_error = None
            if headset:
                await update_headset(headset, bool(track and track.playing))
        except ImportError:
            raise SystemExit("Missing packages. Run the pip command at the top of this file.")
        except (OSError, KeyError, ValueError) as error:
            # Keyboard unplugged or refused: report once, then keep retrying.
            message = str(error)
            if message != last_error:
                print(f"Problem, retrying: {message}")
                last_error = message
            gg.reset()
            await asyncio.sleep(3)
        await asyncio.sleep(max(0.0, pause - (time.monotonic() - now)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Spotify now playing on a SteelSeries OLED")
    parser.add_argument("--demo", action="store_true", help="show a fake track to test the screen")
    parser.add_argument("--install", action="store_true", help="start at login, and start now")
    parser.add_argument("--uninstall", action="store_true", help="stop it and remove the autostart")
    args = parser.parse_args()
    if args.install or args.uninstall:
        install() if args.install else uninstall()
        sys.exit()
    claim_single_copy()
    try:
        asyncio.run(run(DemoReader() if args.demo else MprisReader()))
    except KeyboardInterrupt:
        print("\nStopped.")
