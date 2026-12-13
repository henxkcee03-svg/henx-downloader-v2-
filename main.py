"""
Henx Downloader 2.0

A Kivy front-end for yt-dlp.

What's new in 2.0 (see the README / buildozer.spec for build notes):
  * Downloads are staged in the app's private folder and then exported to the
    public Downloads collection through MediaStore (Android 10+), which fixes
    the "can't write to /sdcard/Download" problem on modern Android.
  * Video / Audio switch, a per-link format picker, optional MP3 (when an
    ffmpeg binary is bundled), playlist support.
  * Pause / resume / retry / remove for every task; failed network downloads
    retry themselves when the connection comes back.
  * Friendly error messages instead of a generic "Link failed".
  * Settings are saved between launches.
  * Real runtime permission requests (notifications, legacy storage).
"""
import os
import re
import json
import math
import time
import shutil
import threading
import itertools
from datetime import datetime
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
from kivy.app import App
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.anchorlayout import AnchorLayout
from kivy.uix.textinput import TextInput
from kivy.uix.button import Button
from kivy.uix.label import Label
from kivy.uix.scrollview import ScrollView
from kivy.uix.spinner import Spinner, SpinnerOption
from kivy.uix.slider import Slider
from kivy.uix.widget import Widget
from kivy.uix.modalview import ModalView
from kivy.uix.image import Image as KivyImage
from kivy.uix.screenmanager import ScreenManager, Screen, SlideTransition
from kivy.graphics import Color, RoundedRectangle, Line, Ellipse, Triangle, PushMatrix, PopMatrix, Rotate
from kivy.graphics.texture import Texture
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.core.clipboard import Clipboard
from kivy.animation import Animation
from kivy.metrics import dp
from kivy.utils import platform
import yt_dlp

# Keep the focused text box visible when the on-screen keyboard opens.
Window.softinput_mode = 'below_target'

# AdMob — optional. Every use is guarded, so if kivmob fails to import or to
# initialise the app simply runs without ads.
try:
    from kivmob import KivMob, TestIds
    ADS_AVAILABLE = True
except Exception:
    ADS_AVAILABLE = False

APP_VERSION = "2.0"
MAX_PLAYLIST_ITEMS = 50
BANNER_HEIGHT = 50  # dp reserved at the bottom while a banner ad is showing

# ---------- AdMob IDs ----------
# Google's published TEST ids. Replace all three (and the App ID in
# buildozer.spec) with your own before a real release.
ADMOB_APP_ID = "ca-app-pub-3940256099942544~3347511713"
ADMOB_BANNER_ID = "ca-app-pub-3940256099942544/6300978111"
ADMOB_INTERSTITIAL_ID = "ca-app-pub-3940256099942544/1033173712"

# ---------- Palette ----------
ACCENT = (0.18, 0.65, 1.0, 1)
ACCENT_2 = (0.36, 0.85, 0.75, 1)
GOOD = (0.35, 0.85, 0.55, 1)
BAD = (0.98, 0.42, 0.45, 1)
WARN = (0.98, 0.75, 0.3, 1)

DARK_PALETTE = {
    'BG': (0, 0, 0, 1),
    'SURFACE': (0.085, 0.09, 0.10, 1),
    'SURFACE_2': (0.16, 0.17, 0.19, 1),
    'BORDER': (0.27, 0.28, 0.31, 1),
    'TEXT_PRIMARY': (1, 1, 1, 1),
    'TEXT_MUTED': (0.62, 0.64, 0.67, 1),
}

BG = DARK_PALETTE['BG']
SURFACE = DARK_PALETTE['SURFACE']
SURFACE_2 = DARK_PALETTE['SURFACE_2']
BORDER = DARK_PALETTE['BORDER']
TEXT_PRIMARY = DARK_PALETTE['TEXT_PRIMARY']
TEXT_MUTED = DARK_PALETTE['TEXT_MUTED']

Window.clearcolor = BG

# Badge text / background / foreground / action-button label for every task state.
STATE_STYLE = {
    'queued':      ("QUEUED",      SURFACE_2,              TEXT_MUTED, "Pause"),
    'downloading': ("DOWNLOADING", (0.16, 0.24, 0.34, 1),  ACCENT,     "Pause"),
    'pausing':     ("PAUSING",     (0.35, 0.28, 0.10, 1),  WARN,       "..."),
    'paused':      ("PAUSED",      (0.35, 0.28, 0.10, 1),  WARN,       "Resume"),
    'saving':      ("SAVING",      (0.13, 0.30, 0.28, 1),  ACCENT_2,   "..."),
    'done':        ("DONE",        (0.13, 0.28, 0.19, 1),  GOOD,       ""),
    'failed':      ("FAILED",      (0.32, 0.14, 0.15, 1),  BAD,        "Retry"),
}

VIDEO_QUALITIES = ('Best', '1080p', '720p', '480p', '360p')
AUDIO_FORMATS = ('M4A', 'MP3')


# ---------- Small helpers (no Kivy dependency, easy to test) ----------

ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
URL_RE = re.compile(r'https?://[^\s<>"\']+', re.I)
FRAGMENT_RE = re.compile(r'\.f\d+\.[a-z0-9]+$')

_MIME = {
    '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mkv': 'video/x-matroska',
    '.webm': 'video/webm', '.mov': 'video/quicktime', '.flv': 'video/x-flv',
    '.3gp': 'video/3gpp',
    '.m4a': 'audio/mp4', '.mp3': 'audio/mpeg', '.opus': 'audio/opus',
    '.ogg': 'audio/ogg', '.aac': 'audio/aac', '.wav': 'audio/wav',
}


def parse_urls(text):
    """Pull every http(s) link out of free text. Bare domains on their own
    line ("youtube.com/watch?v=...") get https:// added. Returns
    (unique_urls_in_order, number_of_lines_that_had_no_link)."""
    urls, seen, bad = [], set(), 0
    for line in (text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        found = URL_RE.findall(line)
        if not found and ' ' not in line and '.' in line and not line.startswith('.'):
            found = ['https://' + line]
        if not found:
            bad += 1
            continue
        for u in found:
            u = u.rstrip('.,;)]}')
            if u not in seen:
                seen.add(u)
                urls.append(u)
    return urls, bad


def fmt_bytes(n):
    if not n:
        return "0 B"
    n = float(n)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f"{n:.0f} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024.0


def fmt_eta(seconds):
    if seconds is None:
        return ""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def tidy_filename(name):
    """yt-dlp saves as 'Title [id].ext' so resumed downloads always map to the
    same file; drop the trailing [id] for the final, user-facing name."""
    stem, ext = os.path.splitext(name)
    cleaned = re.sub(r'\s*\[[^\[\]]+\]\s*$', '', stem).strip()
    return (cleaned or stem) + ext


def unique_path(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    i = 1
    while os.path.exists(f"{stem} ({i}){ext}"):
        i += 1
    return f"{stem} ({i}){ext}"


def guess_mime(name, kind):
    ext = os.path.splitext(name)[1].lower()
    if ext == '.webm' and kind == 'audio':
        return 'audio/webm'
    return _MIME.get(ext, 'application/octet-stream')


def clean_subfolder(name):
    return re.sub(r'[^\w\- ]', '', name or '').strip()[:40]


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


_ERROR_RULES = [
    (('unsupported url',), "This link isn't supported", False),
    (('private video', 'video is private', 'is a private'), "This video is private", False),
    (('members-only', 'members only', 'join this channel'), "This is members-only content", False),
    (('sign in to confirm', 'confirm you', 'confirm your age', 'login required', 'age-restricted'),
     "The site wants a sign-in or bot check — try again later", False),
    (('not available in your country', 'geo restrict', 'geo-restrict', 'blocked it in your country'),
     "Not available in your region", False),
    (('video unavailable', 'this video is unavailable', 'has been removed', 'no longer available',
      'been terminated'), "This video is unavailable or was removed", False),
    (('copyright',), "Blocked for copyright reasons", False),
    (('http error 403', '403: forbidden'), "The site blocked the request (403) — try again later", False),
    (('http error 404', '404: not found'), "Not found (404) — check the link", False),
    (('http error 429', 'too many requests'), "Too many requests — wait a bit, then retry", False),
    (('requested format is not available',),
     "That quality isn't available for this link — try Best", False),
    (('ffmpeg', 'ffprobe'), "This option needs ffmpeg, which isn't bundled in this build", False),
    (('no space left',), "Your phone is out of storage space", False),
    (('permission denied', 'errno 13'), "Storage permission was denied", False),
    (('getaddrinfo', 'urlopen error', 'timed out', 'timeout', 'connection reset',
      'connection aborted', 'network is unreachable', 'temporary failure',
      'unable to download webpage', 'remote end closed', 'incompleteread',
      'ssl error', 'sslerror', 'connection refused', 'name resolution'),
     "Network problem — check your connection", True),
]


def friendly_error(raw):
    """Turn a yt-dlp / OS error string into (short message, is_network_error)."""
    text = ANSI_RE.sub('', str(raw or '')).strip()
    low = text.lower()
    for needles, message, is_net in _ERROR_RULES:
        if any(n in low for n in needles):
            return message, is_net
    first = text.splitlines()[0] if text else ''
    first = re.sub(r'^ERROR:\s*', '', first)
    first = re.sub(r'^\[[^\]]+\]\s*[^:\s]*:\s*', '', first)
    if not first:
        return "Download failed", False
    return (first[:70] + ('…' if len(first) > 70 else '')), False


_CancelBase = getattr(getattr(yt_dlp, 'utils', None), 'DownloadCancelled', Exception)


class _Interrupted(_CancelBase):
    """Raised from inside yt-dlp's progress hook to stop a download (pause or
    remove). Subclassing DownloadCancelled makes yt-dlp abort the whole run
    instead of skipping to the next playlist entry."""


class _TaskLogger:
    """Quiet yt-dlp logger that remembers the last error so the UI can show a
    real reason instead of a generic failure."""
    def __init__(self):
        self.last_error = ''

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        self.last_error = ANSI_RE.sub('', str(msg))
        print('[yt-dlp]', self.last_error)


class Task:
    """One link in the queue. Options are captured when the task is created so
    changing the UI later doesn't alter a task that is paused or retried."""
    def __init__(self, tid, url, kind, quality, audio_fmt, custom_format):
        self.id = tid
        self.url = url
        self.kind = kind                  # 'video' | 'audio'
        self.quality = quality
        self.audio_fmt = audio_fmt        # 'M4A' | 'MP3'
        self.custom_format = custom_format
        self.status = 'queued'
        self.pause = threading.Event()
        self.removed = False
        self.net_failed = False
        self.title = None
        self.row = None
        self.future = None
        self.tmpdir = None
        self._last_ui = 0.0


# ---------- Vector icons ----------
# Drawn on-canvas instead of using unicode glyphs (which have no guaranteed
# font support on Android and were rendering as empty "tofu" boxes). Every
# icon redraws itself on resize and supports a color-fade + a spin, so the
# nav bar and buttons can animate instead of sitting static.

class VectorIcon(Widget):
    def __init__(self, color=None, icon_size=22, **kwargs):
        super().__init__(size_hint=(None, None), size=(dp(icon_size), dp(icon_size)), **kwargs)
        self._color = list(color if color else TEXT_MUTED)
        with self.canvas:
            PushMatrix()
            self._rotate = Rotate(angle=0, origin=self.center)
            self._gcolor = Color(*self._color)
            self._build()
            PopMatrix()
        self.bind(pos=self._redraw, size=self._redraw)
        self._redraw()

    def _build(self):
        """Subclasses create their Line/Triangle instructions here."""
        raise NotImplementedError

    def _redraw(self, *args):
        self._rotate.origin = self.center

    def set_color(self, color, animate=True):
        if animate:
            Animation(rgba=list(color), d=0.18, t='out_quad').start(self._gcolor)
        else:
            self._gcolor.rgba = list(color)

    def spin(self, degrees=180, duration=0.4):
        Animation(angle=self._rotate.angle + degrees, d=duration, t='out_cubic').start(self._rotate)

    def bounce(self):
        # A quick playful wiggle built from the same Rotate.angle property
        # spin() uses — a tap "bounce" without touching widget size/layout.
        base = self._rotate.angle
        anim = (Animation(angle=base - 12, d=0.05, t='out_quad')
                + Animation(angle=base + 9, d=0.08, t='in_out_quad')
                + Animation(angle=base, d=0.09, t='out_back'))
        anim.start(self._rotate)


class HomeIcon(VectorIcon):
    def _build(self):
        self._roof = Line(points=[0, 0, 0, 0, 0, 0], width=dp(1.8), joint='round', cap='round')
        self._body = Line(width=dp(1.7))
        self._door = Line(width=dp(1.4))

    def _redraw(self, *args):
        super()._redraw(*args)
        x, y = self.pos
        w, h = self.size
        roof_h = h * 0.42
        self._roof.points = [
            x + w * 0.06, y + h - roof_h,
            x + w * 0.5, y + h - dp(1),
            x + w * 0.94, y + h - roof_h,
        ]
        body_top = y + h - roof_h + dp(1)
        body_y = y + h * 0.08
        self._body.rectangle = (x + w * 0.16, body_y, w * 0.68, body_top - body_y)
        door_w, door_h = w * 0.2, (body_top - body_y) * 0.5
        self._door.rectangle = (x + w / 2 - door_w / 2, body_y, door_w, door_h)


class SettingsIcon(VectorIcon):
    N_TEETH = 8

    def _build(self):
        self._outer = Line(width=dp(1.8))
        self._inner = Line(width=dp(1.6))
        self._teeth = [Line(width=dp(2.0)) for _ in range(self.N_TEETH)]

    def _redraw(self, *args):
        super()._redraw(*args)
        cx, cy = self.center
        w, h = self.size
        r_outer = min(w, h) * 0.30
        r_inner = min(w, h) * 0.13
        self._outer.circle = (cx, cy, r_outer)
        self._inner.circle = (cx, cy, r_inner)
        r1, r2 = r_outer * 1.05, r_outer * 1.42
        for i, tooth in enumerate(self._teeth):
            angle = (2 * math.pi / self.N_TEETH) * i
            ca, sa = math.cos(angle), math.sin(angle)
            tooth.points = [cx + r1 * ca, cy + r1 * sa, cx + r2 * ca, cy + r2 * sa]


class ProfileIcon(VectorIcon):
    def _build(self):
        self._head = Line(width=dp(1.8))
        self._shoulders = Line(width=dp(1.8), cap='round')

    def _redraw(self, *args):
        super()._redraw(*args)
        x, y = self.pos
        w, h = self.size
        head_r = w * 0.185
        head_cx, head_cy = x + w * 0.5, y + h * 0.72
        self._head.circle = (head_cx, head_cy, head_r)
        self._shoulders.ellipse = (x + w * 0.14, y + h * 0.02, w * 0.72, h * 0.62, 180, 360)


class HelpIcon(VectorIcon):
    """A simple question-mark glyph, hand-drawn as a curve + dot to match
    the other icons instead of relying on a font's '?' glyph."""
    def _build(self):
        self._ring = Line(width=dp(1.8))
        self._hook = Line(width=dp(1.9), cap='round', joint='round')
        self._dot = Line(width=dp(2.4), cap='round')

    def _redraw(self, *args):
        super()._redraw(*args)
        x, y = self.pos
        w, h = self.size
        cx = x + w * 0.5
        self._ring.circle = (cx, y + h * 0.5, w * 0.42)
        self._hook.bezier = [
            cx - w * 0.16, y + h * 0.62,
            cx - w * 0.05, y + h * 0.78,
            cx + w * 0.14, y + h * 0.62,
            cx, y + h * 0.44,
        ]
        dot_y = y + h * 0.2
        self._dot.points = [cx, dot_y, cx, dot_y]


class HistoryIcon(VectorIcon):
    """A clock face with a small counter-clockwise rewind tick, for the
    download-history tab — reads as "past activity" rather than a plain
    clock."""
    def _build(self):
        self._ring = Line(width=dp(1.8))
        self._hands = Line(width=dp(1.8), joint='round', cap='round')
        self._tick = Line(width=dp(1.6), cap='round', joint='round')

    def _redraw(self, *args):
        super()._redraw(*args)
        cx, cy = self.center
        w, h = self.size
        r = min(w, h) * 0.36
        self._ring.circle = (cx, cy, r)
        self._hands.points = [
            cx, cy + r * 0.55,
            cx, cy,
            cx + r * 0.42, cy - r * 0.1,
        ]
        self._tick.points = [
            cx - r * 0.85, cy + r * 0.55,
            cx - r * 0.98, cy + r * 0.05,
            cx - r * 0.55, cy + r * 0.15,
        ]



# ---------- Reusable styled widgets ----------

class Card(BoxLayout):
    def __init__(self, radius=22, bg=SURFACE, border=BORDER, **kwargs):
        super().__init__(**kwargs)
        self._radius = radius
        with self.canvas.before:
            Color(*bg)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[radius])
            Color(*border)
            self._line = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, radius), width=1)
        self.bind(pos=self._update, size=self._update)

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size
        self._line.rounded_rectangle = (self.x, self.y, self.width, self.height, self._radius)


class GhostButton(Button):
    def __init__(self, border=BORDER, radius=24, **kwargs):
        super().__init__(**kwargs)
        self.background_normal = ''
        self.background_down = ''
        self.background_color = (0, 0, 0, 0)
        self.color = TEXT_PRIMARY
        self.bold = True
        self._radius = radius
        with self.canvas.before:
            Color(*SURFACE_2)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[radius])
            Color(*border)
            self._line = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, radius), width=1)
        self.bind(pos=self._update, size=self._update)

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size
        self._line.rounded_rectangle = (self.x, self.y, self.width, self.height, self._radius)


class RoundedSpinnerOption(SpinnerOption):
    """One row in the dropdown list. Kivy's default option is a plain
    square grey button — this reads the current theme colors so it
    matches dark or light mode instead of always looking like the
    unthemed default."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.background_normal = ''
        self.background_down = ''
        self.background_color = (0, 0, 0, 0)
        self.color = TEXT_PRIMARY
        self.font_size = '13sp'
        with self.canvas.before:
            Color(*SURFACE_2)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(10)])
        self.bind(pos=self._update, size=self._update)

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size


class RoundedSpinner(Spinner):
    """A Spinner with a true pill-shaped background (radius = half the
    height, so it's fully rounded regardless of size) instead of Kivy's
    default sharp-cornered box."""
    def __init__(self, **kwargs):
        kwargs.setdefault('option_cls', RoundedSpinnerOption)
        super().__init__(**kwargs)
        self.background_normal = ''
        self.background_down = ''
        self.background_color = (0, 0, 0, 0)
        self.color = TEXT_PRIMARY
        with self.canvas.before:
            Color(*SURFACE_2)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(18)])
            Color(*BORDER)
            self._line = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(18)), width=1.2)
        self.bind(pos=self._update, size=self._update)

    def _update(self, *args):
        radius = self.height / 2
        self._rect.pos = self.pos
        self._rect.size = self.size
        self._rect.radius = [radius]
        self._line.rounded_rectangle = (self.x, self.y, self.width, self.height, radius)


class RoundedTextInput(TextInput):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.background_color = (0, 0, 0, 0)
        self.background_normal = ''
        self.background_active = ''
        self.foreground_color = TEXT_PRIMARY
        self.hint_text_color = TEXT_MUTED
        self.cursor_color = ACCENT
        self.padding = [dp(14), dp(14), dp(14), dp(14)]
        with self.canvas.before:
            Color(*SURFACE_2)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[20])
            Color(*BORDER)
            self._line = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, 20), width=1)
        self.bind(pos=self._update, size=self._update)

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size
        self._line.rounded_rectangle = (self.x, self.y, self.width, self.height, 20)


class RoundedProgressBar(Widget):
    """Custom progress bar drawn with rounded canvas rectangles, replacing
    Kivy's stock ProgressBar (which renders as a default grey/blocky bar
    that clashed with the rest of the rounded, dark custom UI)."""
    def __init__(self, value=0, max=100, track=SURFACE_2, fill=ACCENT, **kwargs):
        super().__init__(**kwargs)
        self.value = value
        self.max = max
        self._fill_color_val = fill
        with self.canvas:
            Color(*track)
            self._track = RoundedRectangle(pos=self.pos, size=self.size, radius=[self.height / 2])
            self._fcolor = Color(*fill)
            self._fill = RoundedRectangle(pos=self.pos, size=(0, self.size[1]), radius=[self.height / 2])
        self.bind(pos=self._redraw, size=self._redraw)

    def _redraw(self, *args):
        r = self.height / 2
        self._track.pos = self.pos
        self._track.size = self.size
        self._track.radius = [r]
        pct = 0 if self.max <= 0 else max(0, min(1, self.value / self.max))
        fill_w = max(self.height, self.width * pct) if pct > 0 else 0
        self._fill.pos = self.pos
        self._fill.size = (fill_w, self.height)
        self._fill.radius = [r]

    def set_value(self, value, animate=True):
        self.value = max(0, min(self.max, value))
        if animate:
            pct = 0 if self.max <= 0 else self.value / self.max
            target_w = max(self.height, self.width * pct) if pct > 0 else 0
            Animation(size=(target_w, self.height), d=0.25, t='out_quad').start(self._fill)
        else:
            self._redraw()


class SectionLabel(Label):
    def __init__(self, text, **kwargs):
        super().__init__(
            text=text, font_size='12sp', bold=True,
            color=TEXT_MUTED, size_hint_y=None, height=dp(20),
            halign='left', valign='middle', **kwargs
        )
        self.bind(size=self.setter('text_size'))


class ToggleSwitch(BoxLayout):
    TRACK_W, TRACK_H = dp(54), dp(30)
    KNOB = dp(24)
    PAD = dp(3)

    def __init__(self, active=False, on_change=None, **kwargs):
        super().__init__(size_hint=(None, None), size=(self.TRACK_W, self.TRACK_H), **kwargs)
        self.active = active
        self.on_change = on_change
        with self.canvas.before:
            self._bg_color = Color(*(ACCENT if active else SURFACE_2))
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[self.TRACK_H / 2])
        with self.canvas.after:
            self._knob_color = Color(0.88, 0.91, 0.95, 1)
            self._knob = RoundedRectangle(pos=self._knob_pos(), size=(self.KNOB, self.KNOB), radius=[self.KNOB / 2])
        self.bind(pos=self._update, size=self._update)
        self.bind(on_touch_down=self._on_touch)

    def _knob_pos(self):
        if self.active:
            return (self.x + self.width - self.KNOB - self.PAD, self.y + self.PAD)
        return (self.x + self.PAD, self.y + self.PAD)

    def _update(self, *args):
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._bg.radius = [self.height / 2]
        self._knob.pos = self._knob_pos()

    def _on_touch(self, instance, touch):
        if self.collide_point(*touch.pos):
            self.active = not self.active
            Animation(rgba=(ACCENT if self.active else SURFACE_2), d=0.16, t='out_quad').start(self._bg_color)
            Animation(pos=self._knob_pos(), d=0.2, t='out_back').start(self._knob)
            if self.on_change:
                self.on_change(self.active)
            return True
        return False


class CheckIcon(VectorIcon):
    def _build(self):
        self._mark = Line(width=dp(2.0), joint='round', cap='round')

    def _redraw(self, *args):
        super()._redraw(*args)
        x, y, w, h = self.x, self.y, self.width, self.height
        self._mark.points = [
            x + w * 0.18, y + h * 0.52,
            x + w * 0.42, y + h * 0.26,
            x + w * 0.85, y + h * 0.72,
        ]


class XIcon(VectorIcon):
    def _build(self):
        self._a = Line(width=dp(2.0), cap='round')
        self._b = Line(width=dp(2.0), cap='round')

    def _redraw(self, *args):
        super()._redraw(*args)
        x, y, w, h = self.x, self.y, self.width, self.height
        pad = w * 0.22
        self._a.points = [x + pad, y + h - pad, x + w - pad, y + pad]
        self._b.points = [x + pad, y + pad, x + w - pad, y + h - pad]


class SummaryBadge(BoxLayout):
    """Replaces the old ✓/✕ text summary with real vector icons next to
    animated counts, so it never renders as empty tofu boxes."""

    def __init__(self, **kwargs):
        super().__init__(orientation='horizontal', size_hint=(None, None),
                          height=dp(24), spacing=dp(4), **kwargs)
        self.width = dp(150)
        self._done = 0
        self._fail = 0
        self._total = 0

        self.check_icon = CheckIcon(color=GOOD, icon_size=15)
        self.done_label = Label(text="0", font_size='12sp', bold=True, color=GOOD,
                                 size_hint_x=None, width=dp(18))
        self.x_icon = XIcon(color=BAD, icon_size=15)
        self.fail_label = Label(text="0", font_size='12sp', bold=True, color=BAD,
                                 size_hint_x=None, width=dp(18))
        self.total_label = Label(text="/0", font_size='12sp', bold=True, color=TEXT_MUTED,
                                  size_hint_x=None, width=dp(30))

        for w in (self.check_icon, self.done_label, self.x_icon, self.fail_label, self.total_label):
            self.add_widget(w)

    def _pop(self, label):
        Animation.cancel_all(label, 'font_size')
        base = 12
        (Animation(font_size=base + 4, d=0.08, t='out_quad')
         + Animation(font_size=base, d=0.12, t='out_back')).start(label)

    def update(self, done, fail, total):
        if done != self._done:
            self.done_label.text = str(done)
            self.check_icon.bounce()
            self._pop(self.done_label)
        if fail != self._fail:
            self.fail_label.text = str(fail)
            self.x_icon.bounce()
            self._pop(self.fail_label)
        if total != self._total:
            self.total_label.text = f"/{total}"
        self._done, self._fail, self._total = done, fail, total


class LoadingDots(Widget):
    """Three animated dots for the splash screen, drawn on canvas so they
    render identically on every device regardless of font support."""

    def __init__(self, dot_color=ACCENT, **kwargs):
        kwargs.setdefault('size_hint', (None, None))
        kwargs.setdefault('size', (dp(64), dp(22)))
        super().__init__(**kwargs)
        self._dots = []
        self._base_pos = []
        with self.canvas:
            Color(*dot_color)
            for _ in range(3):
                self._dots.append(Ellipse(pos=(0, 0), size=(dp(10), dp(10))))
        self.bind(pos=self._layout, size=self._layout)
        self._layout()
        Clock.schedule_once(lambda dt: self._start(), 0.05)

    def _layout(self, *args):
        spacing = dp(20)
        start_x = self.center_x - spacing
        self._base_pos = []
        for i, dot in enumerate(self._dots):
            pos = (start_x + i * spacing - dp(5), self.center_y - dp(5))
            dot.pos = pos
            self._base_pos.append(pos)

    def _start(self):
        for i, dot in enumerate(self._dots):
            Clock.schedule_once(lambda dt, d=dot, idx=i: self._loop(d, idx), i * 0.15)

    def _loop(self, dot, idx):
        base = self._base_pos[idx]
        up = Animation(pos=(base[0], base[1] + dp(9)), d=0.28, t='out_quad')
        down = Animation(pos=base, d=0.28, t='in_quad')
        seq = up + down
        seq.repeat = True
        seq.start(dot)


class NavBar(BoxLayout):
    def __init__(self, on_select, **kwargs):
        super().__init__(orientation='horizontal', size_hint_y=None, height=dp(64), **kwargs)
        with self.canvas.before:
            Color(*SURFACE)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[0])
            Color(*BORDER)
            self._line = Line(points=[], width=1)
        self.bind(pos=self._update, size=self._update)

        self.buttons = {}
        tabs = [
            ('home', HomeIcon, 'HOME'),
            ('history', HistoryIcon, 'HISTORY'),
            ('settings', SettingsIcon, 'SETTINGS'),
            ('about', ProfileIcon, 'ABOUT'),
            ('help', HelpIcon, 'HELP'),
        ]
        for key, icon_cls, label in tabs:
            btn = NavButton(icon_cls, label, on_press=lambda k=key: on_select(k))
            self.buttons[key] = btn
            self.add_widget(btn)
        self.set_active('home')

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size
        self._line.points = [self.x, self.top, self.x + self.width, self.top]

    def set_active(self, key):
        for k, btn in self.buttons.items():
            btn.set_active(k == key)


# ---------- New / reworked widgets (2.0) ----------

def make_gradient_texture(c1, c2, steps=64):
    """A 1-pixel-tall horizontal gradient texture, stretched by the GPU."""
    tex = Texture.create(size=(steps, 1), colorfmt='rgba')
    buf = bytearray()
    for i in range(steps):
        t = i / (steps - 1)
        for k in range(4):
            buf.append(max(0, min(255, int(255 * (c1[k] + (c2[k] - c1[k]) * t)))))
    tex.blit_buffer(bytes(buf), colorfmt='rgba', bufferfmt='ubyte')
    tex.mag_filter = 'linear'
    tex.min_filter = 'linear'
    return tex


class GradientButton(Button):
    """Primary button: blue-to-teal gradient pill. Falls back to a flat colour
    if the gradient texture can't be created."""
    def __init__(self, c1=ACCENT, c2=ACCENT_2, text_color=(0.03, 0.05, 0.07, 1),
                 radius=26, show_play_icon=False, **kwargs):
        super().__init__(**kwargs)
        self.background_normal = ''
        self.background_down = ''
        self.background_color = (0, 0, 0, 0)
        self.color = text_color
        self.bold = True
        self._radius = radius
        self._show_play_icon = show_play_icon
        try:
            tex = make_gradient_texture(c1, c2)
        except Exception:
            tex = None
        self._base = (1, 1, 1, 1) if tex is not None else tuple(c1)
        with self.canvas.before:
            self._c = Color(*self._base)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[radius], texture=tex)
        if show_play_icon:
            with self.canvas.after:
                self._icon_color = Color(*text_color)
                self._play_tri = Triangle()
            self._start_idle_pulse()
        self.bind(pos=self._update, size=self._update, state=self._on_state)
        self._update()

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size
        if self._show_play_icon:
            cx = self.x + dp(26)
            cy = self.center_y
            s = dp(8)
            self._play_tri.points = [cx - s * 0.55, cy + s, cx - s * 0.55, cy - s, cx + s * 0.95, cy]

    def _on_state(self, instance, value):
        if value == 'down':
            self._c.rgba = tuple(c * 0.8 for c in self._base[:3]) + (1,)
        else:
            self._c.rgba = self._base

    def _start_idle_pulse(self):
        pulse = (Animation(a=0.5, d=0.6, t='in_out_sine') + Animation(a=1, d=0.6, t='in_out_sine'))
        pulse.repeat = True
        pulse.start(self._icon_color)


class CloseButton(Button):
    """Small transparent button with a drawn ✕ (no font glyph needed)."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.background_normal = ''
        self.background_down = ''
        self.background_color = (0, 0, 0, 0)
        with self.canvas.after:
            Color(*TEXT_MUTED)
            self._a = Line(width=dp(1.5), cap='round')
            self._b = Line(width=dp(1.5), cap='round')
        self.bind(pos=self._upd, size=self._upd)
        self._upd()

    def _upd(self, *args):
        cx, cy = self.center
        r = dp(5)
        self._a.points = [cx - r, cy - r, cx + r, cy + r]
        self._b.points = [cx - r, cy + r, cx + r, cy - r]


class Pill(BoxLayout):
    """Rounded status chip. Width now follows the text, so long labels such as
    DOWNLOADING no longer spill out of a fixed-width chip."""
    def __init__(self, text="", bg=SURFACE_2, fg=TEXT_MUTED, **kwargs):
        super().__init__(size_hint=(None, None), height=dp(26), padding=[dp(10), 0], **kwargs)
        self._fit(text)
        with self.canvas.before:
            self._c = Color(*bg)
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[13])
        self.bind(pos=self._update, size=self._update)
        self.label = Label(text=text, font_size='11sp', bold=True, color=fg)
        self.add_widget(self.label)

    def _fit(self, text):
        self.width = max(dp(64), dp(22) + len(text) * dp(7.4))

    def _update(self, *args):
        self._rect.pos = self.pos
        self._rect.size = self.size

    def set(self, text, bg, fg):
        self.label.text = text
        self.label.color = fg
        self._c.rgba = bg
        self._fit(text)


class SettingsRow(BoxLayout):
    """A labeled row inside a settings card: title + optional subtitle on the
    left, a control on the right. The row grows to fit wrapped subtitles."""
    def __init__(self, title, control, subtitle=None, control_width=None, **kwargs):
        super().__init__(orientation='horizontal', size_hint_y=None, spacing=dp(10), **kwargs)
        text_wrap = BoxLayout(orientation='vertical', size_hint_y=None, spacing=dp(2))
        text_wrap.bind(minimum_height=text_wrap.setter('height'))

        title_lbl = Label(text=title, font_size='14sp', color=TEXT_PRIMARY, bold=True,
                          halign='left', valign='top', size_hint_y=None, height=dp(20))
        title_lbl.bind(width=lambda inst, w: setattr(inst, 'text_size', (w, None)))
        text_wrap.add_widget(title_lbl)

        if subtitle:
            sub_lbl = Label(text=subtitle, font_size='11sp', color=TEXT_MUTED,
                            halign='left', valign='top', size_hint_y=None)
            sub_lbl.bind(width=lambda inst, w: setattr(inst, 'text_size', (w, None)))
            sub_lbl.bind(texture_size=lambda inst, ts: setattr(inst, 'height', ts[1]))
            text_wrap.add_widget(sub_lbl)

        self.add_widget(text_wrap)
        control_wrap = BoxLayout(size_hint=(None, 1), width=control_width or dp(64))
        control_wrap.add_widget(control)
        self.add_widget(control_wrap)

        text_wrap.bind(height=self._sync_height)
        self.height = max(dp(56), text_wrap.height + dp(20))

    def _sync_height(self, instance, value):
        self.height = max(dp(56), value + dp(20))


class SegmentedControl(BoxLayout):
    """Pill-shaped two-or-more way switch with a sliding highlight."""
    PAD = dp(3)

    def __init__(self, options, selected=0, on_select=None, **kwargs):
        kwargs.setdefault('size_hint_y', None)
        kwargs.setdefault('height', dp(38))
        super().__init__(padding=[self.PAD] * 4, **kwargs)
        self.options = list(options)
        self.index = selected
        self.on_select = on_select
        with self.canvas.before:
            Color(*SURFACE_2)
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(19)])
            Color(*BORDER)
            self._border = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(19)), width=1)
            Color(*ACCENT)
            self._pill = RoundedRectangle(pos=self.pos, size=(0, 0), radius=[dp(16)])
        self.buttons = []
        for i, text in enumerate(self.options):
            b = Button(text=text, background_normal='', background_down='',
                       background_color=(0, 0, 0, 0), bold=True, font_size='13sp',
                       color=TEXT_PRIMARY)
            b.bind(on_release=lambda inst, idx=i: self.select(idx))
            self.buttons.append(b)
            self.add_widget(b)
        self.bind(pos=self._layout, size=self._layout)
        self._place(animate=False)

    def _layout(self, *args):
        self._place(animate=False)

    def _place(self, animate):
        n = max(1, len(self.options))
        w = (self.width - 2 * self.PAD) / n
        h = self.height - 2 * self.PAD
        pos = (self.x + self.PAD + self.index * w, self.y + self.PAD)
        size = (w, h)
        self._bg.pos = self.pos
        self._bg.size = self.size
        self._border.rounded_rectangle = (self.x, self.y, self.width, self.height, dp(19))
        if animate:
            Animation(pos=pos, size=size, d=0.2, t='out_cubic').start(self._pill)
        else:
            self._pill.pos = pos
            self._pill.size = size
        for i, b in enumerate(self.buttons):
            b.color = (0.03, 0.05, 0.07, 1) if i == self.index else TEXT_PRIMARY

    def select(self, idx, notify=True):
        if idx == self.index:
            return
        self.index = idx
        self._place(animate=True)
        if notify and self.on_select:
            self.on_select(idx)


class NavButton(BoxLayout):
    """A single bottom-nav tab: vector icon + label, with a sliding accent
    bar on top when active."""
    def __init__(self, icon_cls, label, on_press=None, **kwargs):
        super().__init__(orientation='vertical', **kwargs)
        self.on_press_cb = on_press
        icon_slot = AnchorLayout(size_hint_y=None, height=dp(26))
        self.icon = icon_cls(color=TEXT_MUTED, icon_size=22)
        icon_slot.add_widget(self.icon)
        self.text_lbl = Label(text=label, font_size='10sp', color=TEXT_MUTED,
                              size_hint_y=None, height=dp(14), bold=True)
        self.add_widget(Widget())
        self.add_widget(icon_slot)
        self.add_widget(self.text_lbl)
        self.add_widget(Widget())
        with self.canvas.after:
            self._ind_color = Color(ACCENT[0], ACCENT[1], ACCENT[2], 0)
            self._ind = RoundedRectangle(pos=(0, 0), size=(dp(26), dp(3)), radius=[dp(2)])
        self.bind(pos=self._update_ind, size=self._update_ind)
        self.bind(on_touch_down=self._on_touch)

    def _update_ind(self, *args):
        self._ind.pos = (self.center_x - dp(13), self.top - dp(3))

    def _on_touch(self, instance, touch):
        if self.collide_point(*touch.pos):
            if isinstance(self.icon, SettingsIcon):
                self.icon.spin(150)
            else:
                self.icon.bounce()
            if self.on_press_cb:
                self.on_press_cb()
            return True
        return False

    def set_active(self, is_active):
        color = ACCENT if is_active else TEXT_MUTED
        self.icon.set_color(color)
        self.text_lbl.color = color
        Animation(a=1 if is_active else 0, d=0.18, t='out_quad').start(self._ind_color)


class TaskRow(Card):
    """One download: title, state badge, progress bar, a status line (speed /
    ETA / error text), an action button (Pause / Resume / Retry) and a remove
    button."""
    def __init__(self, title, on_action=None, on_remove=None, **kwargs):
        super().__init__(orientation='vertical', size_hint_y=None, height=dp(92),
                         padding=[dp(14), dp(10)], spacing=dp(6), radius=18, **kwargs)

        top = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(26), spacing=dp(6))
        self.title_label = Label(
            text=title, font_size='13sp', bold=True, color=TEXT_PRIMARY,
            halign='left', valign='middle', shorten=True, shorten_from='right'
        )
        self.title_label.bind(size=self.title_label.setter('text_size'))
        top.add_widget(self.title_label)
        self.badge = Pill(text="QUEUED", bg=SURFACE_2, fg=TEXT_MUTED)
        top.add_widget(self.badge)
        self.close_btn = CloseButton(size_hint=(None, None), size=(dp(26), dp(26)))
        self.close_btn.bind(on_press=lambda *a: on_remove() if on_remove else None)
        top.add_widget(self.close_btn)
        self.add_widget(top)

        bar_wrap = BoxLayout(size_hint_y=None, height=dp(8))
        self.bar = RoundedProgressBar(max=100, value=0, size_hint_y=None, height=dp(8))
        bar_wrap.add_widget(self.bar)
        self.add_widget(bar_wrap)

        bottom = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(26), spacing=dp(8))
        self.info_label = Label(text="Waiting…", font_size='11sp', color=TEXT_MUTED,
                                halign='left', valign='middle', shorten=True, shorten_from='right')
        self.info_label.bind(size=self.info_label.setter('text_size'))
        bottom.add_widget(self.info_label)
        self.action_btn = GhostButton(text="Pause", size_hint=(None, None), size=(dp(76), dp(26)),
                                      font_size='11sp', radius=13)
        self.action_btn.bind(on_press=lambda *a: on_action() if on_action else None)
        bottom.add_widget(self.action_btn)
        self.add_widget(bottom)

    def set_progress(self, pct, text=None):
        if pct is not None:
            pct = max(0, min(100, pct))
            self.bar.set_value(pct)
            if text is None:
                text = f"{int(pct)}%"
        if text is not None:
            self.info_label.text = text
            self.info_label.color = TEXT_MUTED

    def set_info(self, text, color=TEXT_MUTED):
        self.info_label.text = text
        self.info_label.color = color

    def set_state(self, state):
        label, bg, fg, btn = STATE_STYLE[state]
        self.badge.set(label, bg, fg)
        self.action_btn.text = btn
        busy = state in ('pausing', 'saving')
        hidden = state == 'done'
        self.action_btn.disabled = busy or hidden
        self.action_btn.opacity = 0 if hidden else (0.45 if busy else 1)


# ---------- Main App ----------

class HenxDownloaderApp(App):

    # ---------- lifecycle ----------

    def build(self):
        self.title = "Henx Downloader"
        self.executor = None
        self._executor_workers = 0
        self.tasks = {}                       # task id -> Task (insertion ordered)
        self._task_ids = itertools.count(1)
        self._batch_signalled = False
        self._inspecting = False
        self._modal = None
        self._last_back = 0.0
        self._confirm_clear_pending = False

        # settings (overwritten by _load_settings)
        self.max_workers = 5
        self.auto_clear = False
        self.notify_on_finish = True
        self.vibrate_on_finish = True
        self.playlist_mode = False
        self.prefer_mp4 = True
        self.wifi_only = False
        self.subfolder = ''
        self.kind = 'video'
        self.quality = 'Best'
        self.audio_fmt = 'M4A'
        # one-off, not persisted: a specific format picked in the format picker
        self.custom_format = None
        self.custom_label = ''

        self.settings_path = os.path.join(self.user_data_dir, 'settings.json')
        self.history_path = os.path.join(self.user_data_dir, 'download_history.json')
        # Downloads are staged here (always writable, no permission needed) and
        # exported to the public Downloads folder when finished.
        self.tmp_root = os.path.join(self.user_data_dir, 'tmp')
        self.ytdlp_cache = os.path.join(self.user_data_dir, 'ytdlp_cache')
        self._sdk = self._android_sdk()
        self._load_settings()
        # Tasks aren't persisted across launches, so partial files from a
        # previous run can never be resumed — start clean.
        shutil.rmtree(self.tmp_root, ignore_errors=True)
        os.makedirs(self.tmp_root, exist_ok=True)

        self.download_history = []
        self.site_counts = {}
        self._load_history()

        # ffmpeg is optional (see buildozer.spec). With it: MP3, merged
        # 1080p+ video. Without it: M4A audio and pre-merged video.
        self.ffmpeg_location = self._find_ffmpeg()

        self.is_online = True
        self.ads = None
        self.downloads_since_ad = 0
        self._ads_ready_to_init = True

        self.root_layout = FloatLayout()

        self.body = BoxLayout(orientation='vertical')
        self.sm = ScreenManager(transition=SlideTransition(duration=0.18))
        self.sm.add_widget(self._build_splash_screen())
        self.sm.add_widget(self._build_home_screen())
        self.sm.add_widget(self._build_history_screen())
        self.sm.add_widget(self._build_settings_screen())
        self.sm.add_widget(self._build_about_screen())
        self.sm.add_widget(self._build_help_screen())
        self.sm.current = 'splash'
        self.body.add_widget(self.sm)

        self.nav_bar = NavBar(on_select=self._switch_screen)
        self.nav_bar.opacity = 0
        self.nav_bar.height = 0
        self.body.add_widget(self.nav_bar)

        self.root_layout.add_widget(self.body)

        Clock.schedule_once(lambda dt: self._leave_splash(), 1.8)

        self._poll_connectivity()
        Clock.schedule_interval(lambda dt: self._poll_connectivity(), 4)

        # toast overlay, sits above everything
        self.toast_label = Label(
            text="", font_size='13sp', bold=True, color=(1, 1, 1, 1),
            size_hint=(None, None), size=(dp(300), dp(40)), halign='center', valign='middle',
            shorten=True, shorten_from='right',
            pos_hint={'center_x': 0.5, 'y': 0.12}, opacity=0
        )
        self.toast_label.bind(size=self.toast_label.setter('text_size'))
        with self.toast_label.canvas.before:
            self._toast_bg_color = Color(0.1, 0.11, 0.14, 0)
            self._toast_bg = RoundedRectangle(pos=self.toast_label.pos, size=self.toast_label.size, radius=[20])
        self.toast_label.bind(pos=self._update_toast_bg, size=self._update_toast_bg)
        self.root_layout.add_widget(self.toast_label)

        Window.bind(on_keyboard=self._on_keyboard)
        return self.root_layout

    def on_pause(self):
        return True   # keep the app (and its downloads) alive in the background

    def on_resume(self):
        self._poll_connectivity()

    def _on_keyboard(self, window, key, *args):
        """Android back button: close a dialog, go back to Home, then require
        a second press to exit."""
        if key != 27:
            return False
        if self._modal is not None:
            self._modal.dismiss()
            return True
        if self.sm.current not in ('home', 'splash'):
            self._switch_screen('home')
            return True
        now = time.monotonic()
        if now - self._last_back < 2.0:
            return False          # let Kivy close the app
        self._last_back = now
        busy = any(t.status in ('queued', 'downloading', 'saving') for t in self.tasks.values())
        self.show_toast("Downloads will stop — press back again to exit" if busy
                        else "Press back again to exit")
        return True

    def _update_toast_bg(self, *args):
        self._toast_bg.pos = self.toast_label.pos
        self._toast_bg.size = self.toast_label.size

    def show_toast(self, message):
        self.toast_label.text = message
        anim = Animation(opacity=1, d=0.15) + Animation(opacity=1, d=1.8) + Animation(opacity=0, d=0.3)
        bg_anim = Animation(a=0.92, d=0.15) + Animation(a=0.92, d=1.8) + Animation(a=0, d=0.3)
        Animation.cancel_all(self.toast_label)
        Animation.cancel_all(self._toast_bg_color)
        anim.start(self.toast_label)
        bg_anim.start(self._toast_bg_color)

    def _switch_screen(self, key):
        order = ['home', 'history', 'settings', 'about', 'help']
        current_idx = order.index(self.sm.current) if self.sm.current in order else 0
        target_idx = order.index(key)
        self.sm.transition.direction = 'left' if target_idx > current_idx else 'right'
        self.sm.current = key
        self.nav_bar.set_active(key)

    # ---------- settings persistence ----------

    def _load_settings(self):
        try:
            with open(self.settings_path, 'r', encoding='utf-8') as f:
                s = json.load(f)
        except Exception:
            return
        try:
            self.max_workers = max(1, min(10, int(s.get('workers', self.max_workers))))
            self.auto_clear = bool(s.get('auto_clear', self.auto_clear))
            self.notify_on_finish = bool(s.get('notify', self.notify_on_finish))
            self.vibrate_on_finish = bool(s.get('vibrate', self.vibrate_on_finish))
            self.playlist_mode = bool(s.get('playlists', self.playlist_mode))
            self.prefer_mp4 = bool(s.get('prefer_mp4', self.prefer_mp4))
            self.wifi_only = bool(s.get('wifi_only', self.wifi_only))
            self.subfolder = clean_subfolder(s.get('subfolder', ''))
            if s.get('kind') in ('video', 'audio'):
                self.kind = s['kind']
            if s.get('quality') in VIDEO_QUALITIES:
                self.quality = s['quality']
            if s.get('audio_fmt') in AUDIO_FORMATS:
                self.audio_fmt = s['audio_fmt']
        except Exception:
            pass

    def _save_settings(self):
        try:
            with open(self.settings_path, 'w', encoding='utf-8') as f:
                json.dump({
                    'workers': self.max_workers, 'auto_clear': self.auto_clear,
                    'notify': self.notify_on_finish, 'vibrate': self.vibrate_on_finish,
                    'playlists': self.playlist_mode, 'prefer_mp4': self.prefer_mp4,
                    'wifi_only': self.wifi_only, 'subfolder': self.subfolder,
                    'kind': self.kind, 'quality': self.quality, 'audio_fmt': self.audio_fmt,
                }, f)
        except Exception:
            pass

    # ---------- Splash screen ----------

    def _build_splash_screen(self):
        screen = Screen(name='splash')
        root = FloatLayout()
        with root.canvas.before:
            Color(0, 0, 0, 1)
            self._splash_bg = RoundedRectangle(pos=root.pos, size=root.size, radius=[0])
        root.bind(pos=self._update_splash_bg, size=self._update_splash_bg)

        center = BoxLayout(orientation='vertical', spacing=dp(18),
                           size_hint=(None, None), size=(dp(140), dp(120)),
                           pos_hint={'center_x': 0.5, 'center_y': 0.5})
        icon_wrap = AnchorLayout(size_hint_y=None, height=dp(64))
        icon_wrap.add_widget(KivyImage(source='icon.png', size_hint=(None, None), size=(dp(64), dp(64))))
        center.add_widget(icon_wrap)

        dots_wrap = AnchorLayout(size_hint_y=None, height=dp(22))
        dots_wrap.add_widget(LoadingDots())
        center.add_widget(dots_wrap)

        root.add_widget(center)
        screen.add_widget(root)
        return screen

    def _update_splash_bg(self, instance, *args):
        self._splash_bg.pos = instance.pos
        self._splash_bg.size = instance.size

    def _leave_splash(self):
        self.sm.current = 'home'
        self.nav_bar.set_active('home')
        self.nav_bar.height = dp(64)
        Animation(opacity=1, d=0.35, t='out_quad').start(self.nav_bar)
        # Ask for permissions now that the UI is up. (2.0: the old
        # "available whenever you need" notification on every launch is gone.)
        self._request_permissions()

    # ---------- Home screen ----------

    def _build_home_screen(self):
        screen = Screen(name='home')
        root = BoxLayout(orientation='vertical', padding=[dp(18), dp(18), dp(18), dp(8)], spacing=dp(10))

        header = BoxLayout(orientation='vertical', size_hint_y=None, height=dp(52), spacing=dp(2))
        title_row = BoxLayout(size_hint_y=None, height=dp(30), spacing=dp(8))
        icon_slot = AnchorLayout(size_hint=(None, 1), width=dp(26))
        icon_slot.add_widget(KivyImage(source='icon.png', size_hint=(None, None), size=(dp(26), dp(26))))
        title_row.add_widget(icon_slot)
        title = Label(
            text="[b]Henx[/b] [color=2ea6ff]Downloader[/color]",
            markup=True, font_size='24sp', halign='left', valign='middle', color=TEXT_PRIMARY
        )
        title.bind(size=title.setter('text_size'))
        title_row.add_widget(title)
        self.status_pill = Pill(text="ONLINE", bg=(0.13, 0.28, 0.19, 1), fg=GOOD)
        title_row.add_widget(self.status_pill)
        header.add_widget(title_row)

        subtitle = Label(
            text="Fast, parallel video & audio downloads", font_size='12sp',
            color=TEXT_MUTED, halign='left', valign='middle', size_hint_y=None, height=dp(18)
        )
        subtitle.bind(size=subtitle.setter('text_size'))
        header.add_widget(subtitle)
        root.add_widget(header)

        # --- links ---
        input_card = Card(orientation='vertical', size_hint_y=None, height=dp(150),
                          padding=dp(14), spacing=dp(8), radius=24)
        input_header = BoxLayout(size_hint_y=None, height=dp(28))
        input_header.add_widget(SectionLabel("SOURCE LINKS"))
        paste_btn = GhostButton(text="Paste", size_hint=(None, None), size=(dp(70), dp(28)), font_size='12sp')
        paste_btn.bind(on_press=self.paste_clipboard)
        clear_btn = GhostButton(text="Clear", size_hint=(None, None), size=(dp(70), dp(28)), font_size='12sp')
        clear_btn.bind(on_press=self.clear_input)
        paste_wrap = BoxLayout(size_hint=(None, None), size=(dp(150), dp(28)), spacing=dp(8))
        paste_wrap.add_widget(paste_btn)
        paste_wrap.add_widget(clear_btn)
        input_header.add_widget(Widget())
        input_header.add_widget(paste_wrap)
        input_card.add_widget(input_header)

        self.url_input = RoundedTextInput(
            hint_text="Paste one or more links, one per line...",
            multiline=True,
        )
        input_card.add_widget(self.url_input)
        root.add_widget(input_card)

        # --- options: Video/Audio switch, quality (or audio format), format picker ---
        options_card = Card(orientation='vertical', size_hint_y=None, height=dp(110),
                            padding=dp(12), spacing=dp(8), radius=24)
        self.type_seg = SegmentedControl(['Video', 'Audio'],
                                         selected=1 if self.kind == 'audio' else 0,
                                         on_select=self._on_type_select)
        options_card.add_widget(self.type_seg)

        opt_row = BoxLayout(size_hint_y=None, height=dp(36), spacing=dp(8))
        self.quality_spinner = RoundedSpinner(
            text=self.audio_fmt if self.kind == 'audio' else self.quality,
            values=AUDIO_FORMATS if self.kind == 'audio' else VIDEO_QUALITIES,
            size_hint_y=None, height=dp(36), font_size='13sp'
        )
        self.quality_spinner.bind(text=self._on_quality_change)
        opt_row.add_widget(self.quality_spinner)
        self.formats_btn = GhostButton(text="Formats", size_hint=(None, 1), width=dp(120),
                                       font_size='12sp', radius=18)
        self.formats_btn.bind(on_press=self.open_format_picker)
        opt_row.add_widget(self.formats_btn)
        options_card.add_widget(opt_row)
        root.add_widget(options_card)

        self.start_btn = GradientButton(text="  START DOWNLOAD", font_size='14sp',
                                        show_play_icon=True, size_hint_y=None, height=dp(52))
        self.start_btn.bind(on_press=self.start_downloads)
        root.add_widget(self.start_btn)

        tasks_header = BoxLayout(size_hint_y=None, height=dp(22))
        tasks_title = Label(
            text="ACTIVE TASKS", font_size='12sp', bold=True, color=TEXT_MUTED,
            halign='left', valign='middle'
        )
        tasks_title.bind(size=tasks_title.setter('text_size'))
        tasks_header.add_widget(tasks_title)
        self.summary_badge = SummaryBadge()
        tasks_header.add_widget(self.summary_badge)
        root.add_widget(tasks_header)

        ctl = BoxLayout(size_hint_y=None, height=dp(32), spacing=dp(6))
        for text, cb in (("Pause All", self.pause_all), ("Resume", self.resume_all),
                         ("Retry", self.retry_failed), ("Clear", self.clear_completed)):
            b = GhostButton(text=text, font_size='11sp', radius=16)
            b.bind(on_press=cb)
            ctl.add_widget(b)
        root.add_widget(ctl)

        scroll = ScrollView(
            size_hint=(1, 1),
            do_scroll_x=False,
            do_scroll_y=True,
            scroll_type=['bars', 'content'],
            bar_width=dp(5),
            bar_color=ACCENT,
            bar_inactive_color=(*BORDER[:3], 0.6),
            bar_margin=dp(2),
            scroll_distance=dp(8),
            scroll_timeout=250,
            always_overscroll=True,
        )
        self.status_box = BoxLayout(orientation='vertical', spacing=dp(8), size_hint_y=None, padding=[0, dp(4)])
        self.status_box.bind(minimum_height=self.status_box.setter('height'))
        self.empty_tasks_lbl = Label(
            text="Nothing downloading yet.\nPaste a link above and tap Start.",
            font_size='12sp', color=TEXT_MUTED, halign='center', valign='middle',
            size_hint_y=None, height=dp(80)
        )
        self.empty_tasks_lbl.bind(size=self.empty_tasks_lbl.setter('text_size'))
        self.status_box.add_widget(self.empty_tasks_lbl)
        scroll.add_widget(self.status_box)
        root.add_widget(scroll)

        screen.add_widget(root)
        self._refresh_formats_btn()
        return screen

    def _on_type_select(self, idx):
        self.kind = 'audio' if idx == 1 else 'video'
        self._clear_custom_format()
        if self.kind == 'audio':
            self.quality_spinner.values = AUDIO_FORMATS
            self.quality_spinner.text = self.audio_fmt
        else:
            self.quality_spinner.values = VIDEO_QUALITIES
            self.quality_spinner.text = self.quality
        self._save_settings()

    def _on_quality_change(self, instance, text):
        if self.kind == 'audio':
            if text in AUDIO_FORMATS:
                self.audio_fmt = text
                if text == 'MP3' and not self.ffmpeg_location:
                    self.show_toast("MP3 needs ffmpeg — this build will save M4A")
        elif text in VIDEO_QUALITIES:
            self.quality = text
        self._clear_custom_format()
        self._save_settings()

    def _clear_custom_format(self):
        self.custom_format = None
        self.custom_label = ''
        self._refresh_formats_btn()

    def _refresh_formats_btn(self):
        if not hasattr(self, 'formats_btn'):
            return
        if self.custom_format:
            self.formats_btn.text = "Fmt: " + self.custom_label[:12]
            self.formats_btn.color = ACCENT
        else:
            self.formats_btn.text = "Formats"
            self.formats_btn.color = TEXT_PRIMARY

    # ---------- History screen ----------

    def _build_history_screen(self):
        screen = Screen(name='history')
        root = BoxLayout(orientation='vertical', padding=[dp(18), dp(20), dp(18), dp(10)], spacing=dp(14))

        title_row = BoxLayout(size_hint_y=None, height=dp(34), spacing=dp(8))
        title = Label(text="Download History", font_size='22sp', bold=True, color=TEXT_PRIMARY,
                      halign='left', valign='middle')
        title.bind(size=title.setter('text_size'))
        title_row.add_widget(title)
        self.clear_history_btn = GhostButton(text="Clear Cache", size_hint=(None, None),
                                             size=(dp(110), dp(34)), font_size='12sp')
        self.clear_history_btn.bind(on_press=self.clear_history)
        title_row.add_widget(self.clear_history_btn)
        root.add_widget(title_row)

        cache_note = Label(
            text="Clears the list below — files already saved to your device aren't deleted.",
            font_size='10.5sp', color=TEXT_MUTED, halign='left', valign='middle',
            size_hint_y=None, height=dp(16)
        )
        cache_note.bind(size=cache_note.setter('text_size'))
        root.add_widget(cache_note)

        top_sites_card = Card(orientation='vertical', size_hint_y=None, padding=dp(16), spacing=dp(10), radius=24)
        top_sites_card.add_widget(SectionLabel("TOP SITES"))
        self.top_sites_row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(34), spacing=dp(8))
        top_sites_card.add_widget(self.top_sites_row)
        self.top_sites_empty_lbl = Label(
            text="Your most-used sources will show up here.", font_size='11.5sp',
            color=TEXT_MUTED, halign='left', valign='middle', size_hint_y=None, height=dp(18)
        )
        self.top_sites_empty_lbl.bind(size=self.top_sites_empty_lbl.setter('text_size'))
        top_sites_card.add_widget(self.top_sites_empty_lbl)
        top_sites_card.bind(minimum_height=top_sites_card.setter('height'))
        root.add_widget(top_sites_card)

        history_header = Label(
            text="COMPLETED DOWNLOADS", font_size='12sp', bold=True, color=TEXT_MUTED,
            halign='left', valign='middle', size_hint_y=None, height=dp(20)
        )
        history_header.bind(size=history_header.setter('text_size'))
        root.add_widget(history_header)

        scroll = ScrollView(size_hint=(1, 1), do_scroll_x=False, bar_width=dp(5), bar_color=ACCENT)
        self.history_list_box = BoxLayout(orientation='vertical', spacing=dp(8), size_hint_y=None, padding=[0, dp(4)])
        self.history_list_box.bind(minimum_height=self.history_list_box.setter('height'))
        scroll.add_widget(self.history_list_box)
        root.add_widget(scroll)

        screen.add_widget(root)
        screen.bind(on_pre_enter=lambda *a: self._refresh_history_screen())
        self._refresh_history_screen()
        return screen

    def _refresh_history_screen(self):
        if not hasattr(self, 'top_sites_row'):
            return

        self.top_sites_row.clear_widgets()
        ranked = sorted(self.site_counts.items(), key=lambda kv: kv[1], reverse=True)[:4]
        if ranked:
            self.top_sites_empty_lbl.opacity = 0
            self.top_sites_empty_lbl.height = 0
            for domain, count in ranked:
                pill = Pill(text=f"{domain} · {count}", bg=SURFACE_2, fg=ACCENT)
                self.top_sites_row.add_widget(pill)
        else:
            self.top_sites_empty_lbl.opacity = 1
            self.top_sites_empty_lbl.height = dp(18)

        self.history_list_box.clear_widgets()
        if not self.download_history:
            empty_lbl = Label(
                text="No downloads yet. Finished downloads will be listed here.",
                font_size='12sp', color=TEXT_MUTED, halign='left', valign='middle',
                size_hint_y=None, height=dp(60)
            )
            empty_lbl.bind(size=empty_lbl.setter('text_size'))
            self.history_list_box.add_widget(empty_lbl)
            return

        for entry in self.download_history:
            card = Card(orientation='vertical', size_hint_y=None, height=dp(76),
                        padding=[dp(14), dp(8)], spacing=dp(4), radius=18)
            top_row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(24), spacing=dp(8))
            name_lbl = Label(text=entry.get('title', 'Unknown'), font_size='13sp', bold=True,
                             color=TEXT_PRIMARY, halign='left', valign='middle',
                             shorten=True, shorten_from='right')
            name_lbl.bind(size=name_lbl.setter('text_size'))
            top_row.add_widget(name_lbl)
            kind = entry.get('kind', 'video')
            kind_pill = Pill(text="AUDIO" if kind == 'audio' else "VIDEO",
                             bg=SURFACE_2, fg=ACCENT_2 if kind == 'audio' else ACCENT)
            top_row.add_widget(kind_pill)
            card.add_widget(top_row)

            meta_row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(26), spacing=dp(8))
            count = entry.get('count', 1)
            extra = f"  ·  {count} files" if count and count > 1 else ""
            meta_lbl = Label(text=f"{entry.get('domain', 'Unknown')}  ·  {entry.get('ts', '')}{extra}",
                             font_size='11sp', color=TEXT_MUTED, halign='left', valign='middle',
                             shorten=True, shorten_from='right')
            meta_lbl.bind(size=meta_lbl.setter('text_size'))
            meta_row.add_widget(meta_lbl)
            again = GhostButton(text="Again", size_hint=(None, None), size=(dp(64), dp(26)),
                                font_size='11sp', radius=13)
            again.bind(on_press=lambda inst, e=entry: self.download_again(e))
            meta_row.add_widget(again)
            card.add_widget(meta_row)

            self.history_list_box.add_widget(card)

    def download_again(self, entry):
        """Puts a past link back in the Home input so it can be re-downloaded."""
        url = entry.get('url', '')
        if not url:
            return
        current = self.url_input.text
        sep = "\n" if current and not current.endswith("\n") else ""
        self.url_input.text = current + sep + url + "\n"
        k = 'audio' if entry.get('kind') == 'audio' else 'video'
        if (k == 'audio') != (self.kind == 'audio'):
            self.type_seg.select(1 if k == 'audio' else 0)
        self._switch_screen('home')
        self.show_toast("Link added — tap Start")

    def _friendly_site_name(self, url):
        try:
            netloc = urlparse(url).netloc.lower()
            if not netloc:
                return "Unknown"
            netloc = netloc.split('@')[-1].split(':')[0]
            parts = netloc.split('.')
            if parts and parts[0] in ('www', 'm', 'mobile') and len(parts) > 2:
                parts = parts[1:]
            base = parts[0] if parts else netloc
            return base.capitalize() if base else "Unknown"
        except Exception:
            return "Unknown"

    def _load_history(self):
        try:
            with open(self.history_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.download_history = data.get('downloads', [])
            self.site_counts = data.get('site_counts', {})
        except Exception:
            self.download_history = []
            self.site_counts = {}

    def _save_history(self):
        try:
            os.makedirs(os.path.dirname(self.history_path), exist_ok=True)
            with open(self.history_path, 'w', encoding='utf-8') as f:
                json.dump({'downloads': self.download_history, 'site_counts': self.site_counts}, f)
        except Exception:
            pass

    def _record_download(self, title, url, kind, count=1):
        domain = self._friendly_site_name(url)
        entry = {
            'title': title,
            'url': url,
            'domain': domain,
            'kind': kind,
            'count': count,
            'ts': datetime.now().strftime('%b %d, %I:%M %p'),
        }
        self.download_history.insert(0, entry)
        self.download_history = self.download_history[:200]
        self.site_counts[domain] = self.site_counts.get(domain, 0) + 1
        self._save_history()
        self._refresh_history_screen()

    def clear_history(self, instance=None):
        if self._confirm_clear_pending:
            self.download_history = []
            self.site_counts = {}
            self._save_history()
            self._refresh_history_screen()
            self._confirm_clear_pending = False
            self.clear_history_btn.text = "Clear Cache"
            self.show_toast("History cleared")
        else:
            self._confirm_clear_pending = True
            self.clear_history_btn.text = "Tap to confirm"
            Clock.schedule_once(self._reset_clear_confirm, 3)

    def _reset_clear_confirm(self, dt):
        self._confirm_clear_pending = False
        if hasattr(self, 'clear_history_btn'):
            self.clear_history_btn.text = "Clear Cache"

    # ---------- AdMob ----------

    def _init_ads(self):
        """Sets up a banner + a preloaded interstitial. Only called once a real
        connectivity check has confirmed we're online. Every SDK call is
        wrapped so a failure just means no ads."""
        self.ads = None
        if not ADS_AVAILABLE or not self.is_online or platform != 'android':
            return
        try:
            ads = KivMob(ADMOB_APP_ID)
        except Exception:
            return
        banner_ok = False
        try:
            ads.new_banner(ADMOB_BANNER_ID, False)
            ads.request_banner()
            ads.show_banner()
            banner_ok = True
        except Exception:
            pass
        try:
            ads.new_interstitial(ADMOB_INTERSTITIAL_ID)
            ads.request_interstitial()
        except Exception:
            pass
        self.ads = ads
        if banner_ok:
            # The banner is a native view pinned to the bottom of the screen,
            # on top of Kivy. Reserve room so it no longer covers the nav bar.
            self.body.padding = [0, 0, 0, dp(BANNER_HEIGHT)]

    def _teardown_ads(self):
        if self.ads:
            try:
                self.ads.hide_banner()
            except Exception:
                pass
        self.ads = None
        self.body.padding = [0, 0, 0, 0]

    def _maybe_show_interstitial(self):
        """Shows the preloaded interstitial roughly every 3rd finished batch."""
        if not self.ads or not self.is_online:
            return
        self.downloads_since_ad += 1
        if self.downloads_since_ad < 3:
            return
        self.downloads_since_ad = 0
        try:
            if self.ads.is_interstitial_loaded():
                self.ads.show_interstitial()
            self.ads.request_interstitial()
        except Exception:
            pass

    # ---------- Settings screen ----------

    def _save_location_text(self):
        return "Downloads/" + self.subfolder if self.subfolder else "Downloads"

    def _build_settings_screen(self, screen=None):
        if screen is None:
            screen = Screen(name='settings')
        else:
            screen.clear_widgets()
        root = BoxLayout(orientation='vertical', padding=[dp(18), dp(20), dp(18), dp(10)], spacing=dp(14))

        title = Label(text="Settings", font_size='22sp', bold=True, color=TEXT_PRIMARY,
                      halign='left', valign='middle', size_hint_y=None, height=dp(34))
        title.bind(size=title.setter('text_size'))
        root.add_widget(title)

        scroll = ScrollView(size_hint=(1, 1))
        content = BoxLayout(orientation='vertical', spacing=dp(14), size_hint_y=None, padding=[0, dp(4)])
        content.bind(minimum_height=content.setter('height'))

        # downloads card
        dl_card = Card(orientation='vertical', size_hint_y=None, padding=dp(16), spacing=dp(4), radius=24)
        dl_card.add_widget(SectionLabel("DOWNLOADS"))

        slider_box = BoxLayout(orientation='horizontal', spacing=dp(6))
        self.workers_slider = Slider(min=1, max=10, value=self.max_workers, step=1)
        self.workers_value_label = Label(text=str(self.max_workers), font_size='14sp', bold=True,
                                         color=ACCENT, size_hint_x=None, width=dp(22))
        self.workers_slider.bind(value=self._on_workers_change)
        slider_box.add_widget(self.workers_slider)
        slider_box.add_widget(self.workers_value_label)
        dl_card.add_widget(SettingsRow(
            "Parallel downloads", slider_box,
            subtitle="How many links download at once", control_width=dp(150)
        ))

        dl_card.add_widget(SettingsRow(
            "Download playlists",
            ToggleSwitch(active=self.playlist_mode, on_change=self._on_playlist_change),
            subtitle=f"Playlist links download every video (up to {MAX_PLAYLIST_ITEMS}). Off = single video only"
        ))
        dl_card.add_widget(SettingsRow(
            "Prefer MP4",
            ToggleSwitch(active=self.prefer_mp4, on_change=self._on_prefer_mp4_change),
            subtitle="Pick MP4 files when a choice exists — plays everywhere"
        ))
        dl_card.add_widget(SettingsRow(
            "Wi-Fi only",
            ToggleSwitch(active=self.wifi_only, on_change=self._on_wifi_only_change),
            subtitle="Don't start downloads on mobile data"
        ))
        dl_card.add_widget(SettingsRow(
            "Auto-clear completed",
            ToggleSwitch(active=self.auto_clear, on_change=self._on_auto_clear_change),
            subtitle="Remove finished tasks once all are done"
        ))
        dl_card.add_widget(SettingsRow(
            "Toast on finish",
            ToggleSwitch(active=self.notify_on_finish, on_change=self._on_notify_change),
            subtitle="Show a message and notification when downloads finish"
        ))
        dl_card.add_widget(SettingsRow(
            "Vibrate on finish",
            ToggleSwitch(active=self.vibrate_on_finish, on_change=self._on_vibrate_change),
            subtitle="Quick buzz when a download finishes or fails"
        ))
        dl_card.bind(minimum_height=dl_card.setter('height'))
        content.add_widget(dl_card)

        # storage card
        storage_card = Card(orientation='vertical', size_hint_y=None, padding=dp(16), spacing=dp(8), radius=24)
        storage_card.add_widget(SectionLabel("STORAGE"))
        self.storage_path_label = Label(
            text="Saves to: " + self._save_location_text(), font_size='12sp', color=TEXT_MUTED,
            halign='left', valign='middle', size_hint_y=None, height=dp(20)
        )
        self.storage_path_label.bind(size=self.storage_path_label.setter('text_size'))
        storage_card.add_widget(self.storage_path_label)

        subfolder_row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(40), spacing=dp(8))
        self.subfolder_input = RoundedTextInput(
            hint_text="Optional subfolder name...", multiline=False, text=self.subfolder,
            size_hint_y=None, height=dp(40), font_size='12sp'
        )
        apply_btn = GhostButton(text="Set", size_hint_x=None, width=dp(60), font_size='12sp')
        apply_btn.bind(on_press=self._apply_subfolder)
        subfolder_row.add_widget(self.subfolder_input)
        subfolder_row.add_widget(apply_btn)
        storage_card.add_widget(subfolder_row)

        temp_btn = GhostButton(text="Clear temporary files", size_hint_y=None, height=dp(38), font_size='12sp')
        temp_btn.bind(on_press=self._clear_temp)
        storage_card.add_widget(temp_btn)
        temp_note = Label(
            text="Frees space used by paused or failed downloads (they'll restart from zero).",
            font_size='10.5sp', color=TEXT_MUTED, halign='left', valign='top',
            size_hint_y=None, height=dp(30)
        )
        temp_note.bind(size=temp_note.setter('text_size'))
        storage_card.add_widget(temp_note)
        storage_card.height = dp(210)
        content.add_widget(storage_card)

        # reset card
        reset_card = Card(orientation='vertical', size_hint_y=None, padding=dp(16), spacing=dp(10), radius=24)
        reset_card.add_widget(SectionLabel("RESET"))
        reset_btn = GhostButton(text="Restore Default Settings", size_hint_y=None, height=dp(42), font_size='13sp')
        reset_btn.bind(on_press=self._reset_settings)
        reset_card.add_widget(reset_btn)
        reset_card.height = dp(96)
        content.add_widget(reset_card)

        scroll.add_widget(content)
        root.add_widget(scroll)
        screen.add_widget(root)
        return screen

    def _on_workers_change(self, instance, value):
        self.max_workers = int(value)
        self.workers_value_label.text = str(int(value))
        self._save_settings()

    def _on_playlist_change(self, active):
        self.playlist_mode = active
        self._save_settings()

    def _on_prefer_mp4_change(self, active):
        self.prefer_mp4 = active
        self._save_settings()

    def _on_wifi_only_change(self, active):
        self.wifi_only = active
        self._save_settings()

    def _on_auto_clear_change(self, active):
        self.auto_clear = active
        self._save_settings()

    def _on_notify_change(self, active):
        self.notify_on_finish = active
        self._save_settings()

    def _on_vibrate_change(self, active):
        self.vibrate_on_finish = active
        self._save_settings()

    def _apply_subfolder(self, instance):
        self.subfolder = clean_subfolder(self.subfolder_input.text)
        self.subfolder_input.text = self.subfolder
        self.storage_path_label.text = "Saves to: " + self._save_location_text()
        self._save_settings()
        self.show_toast("New downloads save to: " + self._save_location_text())

    def _clear_temp(self, instance=None):
        busy = {t.tmpdir for t in self.tasks.values()
                if t.status in ('queued', 'downloading', 'pausing', 'saving')}
        freed = 0
        try:
            for name in os.listdir(self.tmp_root):
                p = os.path.join(self.tmp_root, name)
                if p in busy:
                    continue
                freed += dir_size(p)
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
        self.show_toast(f"Freed {fmt_bytes(freed)}")

    def _reset_settings(self, instance):
        self.max_workers = 5
        self.auto_clear = False
        self.notify_on_finish = True
        self.vibrate_on_finish = True
        self.playlist_mode = False
        self.prefer_mp4 = True
        self.wifi_only = False
        self.subfolder = ''
        self._save_settings()
        self.show_toast("Settings restored to default")
        self._rebuild_settings_screen()

    def _rebuild_settings_screen(self):
        """Rebuilds the Settings screen in place so every control reflects the
        new state immediately."""
        self._build_settings_screen(screen=self.sm.get_screen('settings'))

    # ---------- About screen ----------

    def _build_about_screen(self):
        screen = Screen(name='about')
        root = BoxLayout(orientation='vertical', padding=[dp(18), dp(20), dp(18), dp(10)], spacing=dp(14))

        title = Label(text="About", font_size='22sp', bold=True, color=TEXT_PRIMARY,
                      halign='left', valign='middle', size_hint_y=None, height=dp(34))
        title.bind(size=title.setter('text_size'))
        root.add_widget(title)

        badge_wrap = BoxLayout(size_hint_y=None, height=dp(56))
        badge_wrap.add_widget(Widget())
        badge_wrap.add_widget(KivyImage(source='icon.png', size_hint=(None, None), size=(dp(56), dp(56))))
        badge_wrap.add_widget(Widget())
        root.add_widget(badge_wrap)

        root.add_widget(Label(text="[b]Henx Downloader[/b]", markup=True, font_size='19sp',
                              color=TEXT_PRIMARY, size_hint_y=None, height=dp(28)))
        root.add_widget(Label(text=f"Version {APP_VERSION}", font_size='12sp', color=TEXT_MUTED,
                              size_hint_y=None, height=dp(18)))
        root.add_widget(Label(text="Fast, parallel media downloads\nfor video and audio links.",
                              font_size='12sp', color=TEXT_MUTED, halign='center',
                              size_hint_y=None, height=dp(40)))

        credits_card = Card(orientation='vertical', size_hint_y=None, height=dp(110),
                            padding=dp(16), spacing=dp(6), radius=24)
        credits_card.add_widget(SectionLabel("BUILT WITH"))
        for line in ["Kivy — UI framework", "yt-dlp — download engine"]:
            lbl = Label(text=line, font_size='12sp', color=TEXT_PRIMARY, halign='left', valign='middle',
                        size_hint_y=None, height=dp(20))
            lbl.bind(size=lbl.setter('text_size'))
            credits_card.add_widget(lbl)
        root.add_widget(credits_card)

        dev_card = Card(orientation='vertical', size_hint_y=None, height=dp(64),
                        padding=dp(16), spacing=dp(4), radius=24)
        dev_card.add_widget(SectionLabel("DEVELOPER"))
        dev_label = Label(text="Made by Henx", font_size='13sp', color=TEXT_PRIMARY,
                          halign='left', valign='middle', size_hint_y=None, height=dp(20))
        dev_label.bind(size=dev_label.setter('text_size'))
        dev_card.add_widget(dev_label)
        root.add_widget(dev_card)

        support_btn = GradientButton(text="Support the Creator", font_size='13sp',
                                     size_hint_y=None, height=dp(46))
        support_btn.bind(on_press=self.support_creator)
        root.add_widget(support_btn)

        btn_row = BoxLayout(orientation='horizontal', spacing=dp(10), size_hint_y=None, height=dp(46))
        share_btn = GhostButton(text="Share App", font_size='13sp')
        share_btn.bind(on_press=self.share_app)
        rate_btn = GhostButton(text="Rate App", font_size='13sp')
        rate_btn.bind(on_press=lambda x: self.show_toast("Thanks for the support!"))
        btn_row.add_widget(share_btn)
        btn_row.add_widget(rate_btn)
        root.add_widget(btn_row)

        root.add_widget(Widget())
        screen.add_widget(root)
        return screen

    # ---------- Help screen ----------

    def _build_help_screen(self):
        screen = Screen(name='help')
        root = BoxLayout(orientation='vertical', padding=[dp(18), dp(20), dp(18), dp(10)], spacing=dp(14))

        title = Label(text="How to Download", font_size='22sp', bold=True, color=TEXT_PRIMARY,
                      halign='left', valign='middle', size_hint_y=None, height=dp(34))
        title.bind(size=title.setter('text_size'))
        root.add_widget(title)

        scroll = ScrollView(size_hint=(1, 1))
        content = BoxLayout(orientation='vertical', spacing=dp(14), size_hint_y=None, padding=[0, dp(4)])
        content.bind(minimum_height=content.setter('height'))

        steps = [
            ("1. Paste your link(s)",
             "Copy a video or audio link, then tap Paste on the Home screen. Put each link on its own line — or paste a message and the links are picked out for you."),
            ("2. Choose Video or Audio",
             "Use the switch above the quality menu. Video lets you cap the quality; Audio saves just the sound (M4A, or MP3 on builds that include ffmpeg)."),
            ("3. Want an exact format?",
             "Paste a single link and tap Formats to see what that link offers (resolution, file type, size). Pick one, or choose Automatic to go back to the quality setting."),
            ("4. Tap Start Download",
             "Every link downloads at the same time, up to the parallel-download limit in Settings. Turn on Download playlists in Settings to grab a whole playlist from one link."),
            ("5. Pause, resume, retry",
             "Each task has its own button: Pause, then Resume to carry on where it stopped. Failed? Tap Retry — or let it retry itself when your connection comes back. The X button removes a task."),
            ("Where do files go?",
             "Everything is saved to your phone's Download folder (or the subfolder you set in Settings), so it shows up in your Files and Gallery apps."),
        ]

        for heading, body in steps:
            card = Card(orientation='vertical', size_hint_y=None, padding=dp(16), spacing=dp(6), radius=24)
            head_lbl = Label(text=heading, font_size='14sp', bold=True, color=ACCENT,
                             halign='left', valign='middle', size_hint_y=None, height=dp(22))
            head_lbl.bind(size=head_lbl.setter('text_size'))
            card.add_widget(head_lbl)
            body_lbl = Label(text=body, font_size='12sp', color=TEXT_MUTED,
                             halign='left', valign='top', size_hint_y=None)
            body_lbl.bind(width=lambda inst, w: setattr(inst, 'text_size', (w, None)))
            body_lbl.bind(texture_size=lambda inst, ts: setattr(inst, 'height', ts[1]))
            card.add_widget(body_lbl)
            card.bind(minimum_height=card.setter('height'))
            content.add_widget(card)

        scroll.add_widget(content)
        root.add_widget(scroll)
        screen.add_widget(root)
        return screen

    # ---------- UI actions ----------

    def clear_input(self, instance=None):
        self.url_input.text = ""
        self._clear_custom_format()

    def paste_clipboard(self, instance=None):
        clip = Clipboard.paste()
        if clip:
            current = self.url_input.text
            sep = "\n" if current and not current.endswith("\n") else ""
            self.url_input.text = current + sep + clip.strip() + "\n"

    def share_app(self, instance=None):
        """Opens Android's native share sheet with a plain-text message."""
        if platform != 'android':
            self.show_toast("Sharing only works on the installed Android app")
            return
        try:
            from plyer import share
            message = (
                "Check out Henx Downloader \u2014 fast, parallel video & audio "
                "downloads. Get it from henxkcee03@gmail.com."
            )
            share.share(title="Henx Downloader", text=message)
        except Exception:
            self.show_toast("Couldn't open the share sheet on this device")

    def support_creator(self, instance=None):
        """Opens an email compose screen addressed to the developer."""
        try:
            from plyer import email
            email.send(
                recipient="henxkcee03@gmail.com",
                subject="Henx Downloader",
                create_chooser=True,
            )
        except Exception:
            self.show_toast("Couldn't open an email app on this device")

    # ---------- task list controls ----------

    def _preview(self, url):
        return url[:40] + ("..." if len(url) > 40 else "")

    def _refresh_empty_state(self):
        has = bool(self.tasks)
        present = self.empty_tasks_lbl.parent is not None
        if has and present:
            self.status_box.remove_widget(self.empty_tasks_lbl)
        elif not has and not present:
            self.status_box.add_widget(self.empty_tasks_lbl)

    def update_summary(self):
        tasks = list(self.tasks.values())
        done = sum(1 for t in tasks if t.status == 'done')
        fail = sum(1 for t in tasks if t.status == 'failed')
        self.summary_badge.update(done, fail, len(tasks))
        self._refresh_empty_state()
        finished = bool(tasks) and all(t.status in ('done', 'failed') for t in tasks)
        if finished and not self._batch_signalled:
            self._batch_signalled = True
            if self.auto_clear:
                Clock.schedule_once(lambda dt: self._clear_done_only(), 0.6)
            Clock.schedule_once(lambda dt: self._maybe_show_interstitial(), 0.8)
        elif not finished:
            self._batch_signalled = False

    def _clear_done_only(self):
        for t in [t for t in self.tasks.values() if t.status == 'done']:
            self._drop_task(t)
        self.update_summary()

    def clear_completed(self, instance=None):
        """Removes finished and failed tasks (paused and active ones stay)."""
        for t in [t for t in self.tasks.values() if t.status in ('done', 'failed')]:
            self._drop_task(t)
        self.update_summary()

    def _drop_task(self, task):
        task.removed = True
        if task.row is not None and task.row.parent is not None:
            task.row.parent.remove_widget(task.row)
        self.tasks.pop(task.id, None)
        if task.status not in ('downloading', 'pausing', 'saving'):
            shutil.rmtree(task.tmpdir or '', ignore_errors=True)

    def remove_task(self, task):
        task.pause.set()
        if task.future is not None:
            task.future.cancel()
        self._drop_task(task)
        self.update_summary()

    def _on_row_action(self, task):
        if task.status in ('queued', 'downloading'):
            self.pause_task(task)
        elif task.status in ('paused', 'failed'):
            self.resume_task(task)

    def pause_task(self, task):
        if task.status not in ('queued', 'downloading'):
            return
        task.pause.set()
        if task.status == 'queued' and task.future is not None and task.future.cancel():
            # never started — can pause instantly
            self._set_task_state(task, 'paused')
            task.row.set_info("Paused — tap Resume to continue")
        else:
            self._set_task_state(task, 'pausing')
            task.row.set_info("Pausing…")
        self.update_summary()

    def resume_task(self, task):
        """Also used for Retry: yt-dlp continues from the partial file."""
        if task.status not in ('paused', 'failed'):
            return
        if not self.is_online:
            self.show_toast("You're offline — connect to the internet")
            return
        task.pause.clear()
        task.net_failed = False
        self._set_task_state(task, 'queued')
        task.row.set_info("Waiting…")
        self._ensure_executor()
        task.future = self.executor.submit(self.download_worker, task)
        self.update_summary()

    def pause_all(self, instance=None):
        n = 0
        for t in list(self.tasks.values()):
            if t.status in ('queued', 'downloading'):
                self.pause_task(t)
                n += 1
        if n == 0:
            self.show_toast("Nothing to pause")

    def resume_all(self, instance=None):
        n = 0
        for t in list(self.tasks.values()):
            if t.status == 'paused':
                self.resume_task(t)
                n += 1
        if n == 0:
            self.show_toast("Nothing is paused")

    def retry_failed(self, instance=None):
        n = 0
        for t in list(self.tasks.values()):
            if t.status == 'failed':
                self.resume_task(t)
                n += 1
        if n == 0:
            self.show_toast("No failed downloads")

    def _set_task_state(self, task, state):
        task.status = state
        if task.row is not None:
            task.row.set_state(state)

    # ---------- permissions / platform helpers ----------

    def _android_sdk(self):
        if platform != 'android':
            return 0
        try:
            from jnius import autoclass
            return int(autoclass('android.os.Build$VERSION').SDK_INT)
        except Exception:
            return 0

    def _request_permissions(self):
        """Android 13+ needs POST_NOTIFICATIONS requested at runtime (declaring
        it in the manifest isn't enough); Android 9 and below also need
        WRITE_EXTERNAL_STORAGE. Android 10+ doesn't, because files are saved
        through MediaStore."""
        if platform != 'android':
            return
        try:
            from android.permissions import request_permissions
            perms = []
            if self._sdk >= 33:
                perms.append('android.permission.POST_NOTIFICATIONS')
            if 0 < self._sdk < 29:
                perms.append('android.permission.WRITE_EXTERNAL_STORAGE')
            if perms:
                request_permissions(perms)
        except Exception as ex:
            print('[perm] request failed:', ex)

    def _find_ffmpeg(self):
        """Looks for an ffmpeg binary: a bundled libffmpeg.so in the app's
        native-library folder on Android (see buildozer.spec), or one on PATH
        elsewhere. Returns what yt-dlp's ffmpeg_location option wants, or None."""
        try:
            if platform == 'android':
                from jnius import autoclass
                PythonActivity = autoclass('org.kivy.android.PythonActivity')
                libdir = str(PythonActivity.mActivity.getApplicationInfo().nativeLibraryDir)
                cand = os.path.join(libdir, 'libffmpeg.so')
                if not os.path.isfile(cand):
                    return None
                # yt-dlp looks for a program *named* ffmpeg, so link to it.
                bindir = os.path.join(self.user_data_dir, 'bin')
                os.makedirs(bindir, exist_ok=True)
                link = os.path.join(bindir, 'ffmpeg')
                try:
                    if os.path.lexists(link):
                        os.remove(link)
                    os.symlink(cand, link)
                except OSError:
                    return cand
                return bindir
            return shutil.which('ffmpeg')
        except Exception:
            return None

    # ---------- format picker ----------

    def open_format_picker(self, instance=None):
        if self._inspecting:
            return
        urls, _bad = parse_urls(self.url_input.text)
        if not urls:
            self.show_toast("Paste a link first")
            return
        if not self.is_online:
            self.show_toast("You're offline — connect to the internet")
            return
        if len(urls) > 1:
            self.show_toast("Checking the first link only")
        self._inspecting = True
        self.formats_btn.text = "Checking…"
        threading.Thread(target=self._inspect_worker, args=(urls[0],), daemon=True).start()

    def _inspect_worker(self, url):
        try:
            opts = {'quiet': True, 'no_warnings': True, 'noplaylist': True,
                    'skip_download': True, 'cachedir': self.ytdlp_cache,
                    'socket_timeout': 20}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if not info or info.get('entries'):
                raise RuntimeError("Format picker works on single videos — use the quality setting for playlists")
            options = self._format_options(info)
            title = info.get('title') or url
            Clock.schedule_once(lambda dt: self._show_format_picker(title, options))
        except Exception as ex:
            msg, _net = friendly_error(str(ex))
            print('[inspect]', ex)
            Clock.schedule_once(lambda dt: self._inspect_failed(msg))

    def _inspect_failed(self, msg):
        self._inspecting = False
        self._refresh_formats_btn()
        self.show_toast(msg)

    def _format_options(self, info):
        """Returns [(label, yt-dlp format string)] for what's selectable.
        Without ffmpeg only complete (video+audio) files are offered, because
        separate streams can't be merged."""
        fmts = info.get('formats') or []
        have_ff = bool(self.ffmpeg_location)
        out = []

        def size_text(f):
            n = f.get('filesize') or f.get('filesize_approx')
            return f" · {fmt_bytes(n)}" if n else ""

        if self.kind == 'audio':
            cands = [f for f in fmts if f.get('vcodec') == 'none' and f.get('acodec') != 'none']
            cands.sort(key=lambda f: f.get('abr') or f.get('tbr') or 0, reverse=True)
            seen = set()
            for f in cands:
                abr = int(f.get('abr') or f.get('tbr') or 0)
                key = (abr, f.get('ext'))
                if key in seen:
                    continue
                seen.add(key)
                label = (f"{abr} kbps" if abr else "audio") + f" · {f.get('ext', '?')}" + size_text(f)
                out.append((label, f['format_id']))
        else:
            cands = [f for f in fmts if f.get('vcodec') != 'none' and f.get('height')]
            cands.sort(key=lambda f: (f.get('height') or 0, f.get('tbr') or 0), reverse=True)
            seen = set()
            for f in cands:
                progressive = f.get('acodec') != 'none'
                if not progressive and not have_ff:
                    continue
                key = (f['height'], f.get('ext'), progressive)
                if key in seen:
                    continue
                seen.add(key)
                label = f"{f['height']}p · {f.get('ext', '?')}" + ("" if progressive else " · merged") + size_text(f)
                fid = f['format_id'] if progressive else f"{f['format_id']}+bestaudio"
                out.append((label, fid))
        return out[:14]

    def _show_format_picker(self, title, options):
        self._inspecting = False
        self._refresh_formats_btn()
        if not options:
            self.show_toast("No separate formats found — using the quality setting")
            return
        modal = ModalView(size_hint=(0.92, 0.78), auto_dismiss=True, background='',
                          background_color=(0, 0, 0, 0), overlay_color=(0, 0, 0, 0.7))
        card = Card(orientation='vertical', padding=dp(14), spacing=dp(8), radius=24)

        head = Label(text="Pick a format", font_size='17sp', bold=True, color=TEXT_PRIMARY,
                     halign='left', valign='middle', size_hint_y=None, height=dp(26))
        head.bind(size=head.setter('text_size'))
        card.add_widget(head)
        sub = Label(text=title, font_size='11sp', color=TEXT_MUTED, halign='left', valign='middle',
                    size_hint_y=None, height=dp(18), shorten=True, shorten_from='right')
        sub.bind(size=sub.setter('text_size'))
        card.add_widget(sub)

        scroll = ScrollView(do_scroll_x=False, bar_width=dp(4), bar_color=ACCENT)
        box = BoxLayout(orientation='vertical', spacing=dp(6), size_hint_y=None)
        box.bind(minimum_height=box.setter('height'))

        def choose(label, fid):
            if fid is None:
                self._clear_custom_format()
            else:
                self.custom_format = fid
                self.custom_label = label
                self._refresh_formats_btn()
            modal.dismiss()

        auto = GhostButton(text="Automatic (use quality setting)", size_hint_y=None,
                           height=dp(44), font_size='13sp', radius=22)
        auto.bind(on_press=lambda inst: choose('', None))
        box.add_widget(auto)
        for label, fid in options:
            b = GhostButton(text=label, size_hint_y=None, height=dp(44), font_size='13sp', radius=22)
            b.bind(on_press=lambda inst, l=label, f=fid: choose(l, f))
            box.add_widget(b)
        scroll.add_widget(box)
        card.add_widget(scroll)

        close = GhostButton(text="Cancel", size_hint_y=None, height=dp(40), font_size='13sp')
        close.bind(on_press=lambda inst: modal.dismiss())
        card.add_widget(close)

        modal.add_widget(card)
        modal.bind(on_dismiss=lambda *a: setattr(self, '_modal', None))
        self._modal = modal
        modal.open()

    # ---------- connectivity ----------

    def check_connectivity(self):
        """True/False for whether the device has an internet-capable network.
        Fails open (assumes online) when the check can't be performed."""
        if platform != 'android':
            return True
        try:
            from jnius import autoclass
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            Context = autoclass('android.content.Context')
            NetworkCapabilities = autoclass('android.net.NetworkCapabilities')
            activity = PythonActivity.mActivity
            conn_mgr = activity.getSystemService(Context.CONNECTIVITY_SERVICE)
            network = conn_mgr.getActiveNetwork()
            if network is None:
                return False
            capabilities = conn_mgr.getNetworkCapabilities(network)
            if capabilities is None:
                return False
            return bool(capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET))
        except Exception:
            return True

    def _is_on_wifi(self):
        if platform != 'android':
            return True
        try:
            from jnius import autoclass
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            Context = autoclass('android.content.Context')
            NetworkCapabilities = autoclass('android.net.NetworkCapabilities')
            conn_mgr = PythonActivity.mActivity.getSystemService(Context.CONNECTIVITY_SERVICE)
            network = conn_mgr.getActiveNetwork()
            if network is None:
                return False
            caps = conn_mgr.getNetworkCapabilities(network)
            if caps is None:
                return False
            return bool(caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
                        or caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET))
        except Exception:
            return True

    def _poll_connectivity(self):
        now_online = self.check_connectivity()
        changed = now_online != self.is_online
        was_online = self.is_online
        self.is_online = now_online
        if hasattr(self, 'status_pill'):
            if now_online:
                self.status_pill.set("ONLINE", (0.13, 0.28, 0.19, 1), GOOD)
            else:
                self.status_pill.set("OFFLINE", (0.32, 0.14, 0.15, 1), BAD)
        if changed and was_online and not now_online:
            self.show_toast("You're offline — connect to the internet")
        elif changed and now_online and not was_online:
            self.show_toast("Back online")
            # downloads that died from a network error pick up where they left off
            for t in list(self.tasks.values()):
                if t.status == 'failed' and t.net_failed:
                    self.resume_task(t)
        # ads are network-dependent: only bring them up once online is confirmed
        if now_online and self.ads is None and self._ads_ready_to_init:
            self._ads_ready_to_init = False
            self._init_ads()

    # ---------- notifications / vibration ----------

    def send_notification(self, title, message):
        """Real Android system notification. Never raises."""
        if platform != 'android':
            return
        try:
            from plyer import notification
            notification.notify(title=title, message=message, app_name="Henx Downloader")
        except Exception:
            pass

    def vibrate_device(self, duration=0.15):
        if platform != 'android':
            return
        try:
            from plyer import vibrator
            vibrator.vibrate(duration)
        except Exception:
            pass

    def _announce_finish(self, success, title):
        if self.notify_on_finish:
            self.show_toast(f"{'Done' if success else 'Failed'}: {title}")
            self.send_notification("Download complete" if success else "Download failed", title)
        if self.vibrate_on_finish:
            self.vibrate_device()

    # ---------- download logic ----------

    def _ensure_executor(self):
        if self.executor is None or self._executor_workers != self.max_workers:
            if self.executor is not None:
                self.executor.shutdown(wait=False)   # running/pending jobs still finish
            self.executor = ThreadPoolExecutor(max_workers=self.max_workers)
            self._executor_workers = self.max_workers

    def start_downloads(self, instance=None):
        if not self.is_online:
            self.show_toast("You're offline — connect to the internet")
            return
        if self.wifi_only and not self._is_on_wifi():
            self.show_toast("Wi-Fi only is on — connect to Wi-Fi first")
            return

        urls, bad = parse_urls(self.url_input.text)
        if not urls:
            self.show_toast("Paste at least one valid link")
            return
        if bad:
            self.show_toast(f"Skipped {bad} line(s) that aren't links")

        live = {t.url for t in self.tasks.values() if t.status != 'done'}
        fresh = [u for u in urls if u not in live]
        if not fresh:
            self.show_toast("Those links are already in the list")
            return
        urls = fresh

        # tidy: finished rows from the previous batch make room for the new one
        for t in [t for t in self.tasks.values() if t.status == 'done']:
            self._drop_task(t)

        audio_fmt = self.audio_fmt
        if self.kind == 'audio' and audio_fmt == 'MP3' and not self.ffmpeg_location:
            audio_fmt = 'M4A'
            self.show_toast("MP3 needs ffmpeg — saving as M4A instead")
        custom = None
        if self.custom_format:
            if len(urls) == 1:
                custom = self.custom_format
            else:
                self.show_toast("Custom format only applies to a single link")

        self._ensure_executor()
        for url in urls:
            task = Task(next(self._task_ids), url, self.kind, self.quality, audio_fmt, custom)
            task.tmpdir = os.path.join(self.tmp_root, f"t{task.id}")
            task.row = TaskRow(self._preview(url),
                               on_action=lambda t=task: self._on_row_action(t),
                               on_remove=lambda t=task: self.remove_task(t))
            self.tasks[task.id] = task
            self._refresh_empty_state()
            self.status_box.add_widget(task.row)
            task.future = self.executor.submit(self.download_worker, task)

        self.url_input.text = ""
        self._clear_custom_format()
        self.update_summary()
        self.show_toast(f"Started {len(urls)} download(s)")

    def build_ydl_opts(self, task, logger):
        os.makedirs(task.tmpdir, exist_ok=True)
        ffmpeg = self.ffmpeg_location
        opts = {
            # "Title [id].ext" keeps a resumed task pointing at the same
            # partial file; the [id] is stripped when the file is exported.
            'outtmpl': os.path.join(task.tmpdir, '%(title).80s [%(id)s].%(ext)s'),
            'quiet': True,
            'no_warnings': True,
            'noprogress': True,
            'logger': logger,
            'progress_hooks': [lambda d, t=task: self.progress_hook(t, d)],
            'noplaylist': not self.playlist_mode,
            'playlistend': MAX_PLAYLIST_ITEMS,
            'ignoreerrors': 'only_download' if self.playlist_mode else False,
            'continuedl': True,
            'retries': 5,
            'fragment_retries': 5,
            'socket_timeout': 25,
            'cachedir': self.ytdlp_cache,
        }
        if ffmpeg:
            opts['ffmpeg_location'] = ffmpeg

        if task.kind == 'audio':
            if task.audio_fmt == 'MP3' and ffmpeg:
                opts['format'] = task.custom_format or 'bestaudio/best'
                opts['postprocessors'] = [{'key': 'FFmpegExtractAudio',
                                           'preferredcodec': 'mp3',
                                           'preferredquality': '192'}]
            else:
                # Native audio stream: no conversion, so no ffmpeg needed.
                opts['format'] = task.custom_format or 'bestaudio[ext=m4a]/bestaudio/best'
            return opts

        h = None if task.quality == 'Best' else int(task.quality.rstrip('p'))
        hf = f'[height<={h}]' if h else ''
        if task.custom_format:
            fmt = task.custom_format
        elif ffmpeg:
            # ffmpeg can merge separate streams, so quality caps work properly
            if self.prefer_mp4:
                fmt = (f'bestvideo*{hf}[ext=mp4]+bestaudio[ext=m4a]/bestvideo*{hf}+bestaudio/'
                       f'best{hf}[ext=mp4]/best{hf}/best')
            else:
                fmt = f'bestvideo*{hf}+bestaudio/best{hf}/best'
        elif self.prefer_mp4:
            fmt = f'best{hf}[ext=mp4]/best{hf}/best'
        else:
            fmt = f'best{hf}/best'
        opts['format'] = fmt
        if ffmpeg:
            opts['merge_output_format'] = 'mp4' if self.prefer_mp4 else None
        return opts

    def progress_hook(self, task, d):
        # runs on the worker thread — only touch the UI through Clock
        if task.pause.is_set() or task.removed:
            raise _Interrupted()
        info = d.get('info_dict') or {}
        title = info.get('title')
        if title and title != task.title:
            task.title = title
            Clock.schedule_once(lambda dt: self._ui_title(task))
        status = d.get('status')
        if status == 'finished':
            Clock.schedule_once(lambda dt: self._ui_progress(task, None, "Finishing…"))
            return
        if status != 'downloading':
            return
        now = time.monotonic()
        if now - task._last_ui < 0.3:
            return
        task._last_ui = now

        total = d.get('total_bytes') or d.get('total_bytes_estimate')
        done = d.get('downloaded_bytes') or 0
        frac = (done / total) if total else 0.0
        if not total and d.get('fragment_count') and d.get('fragment_index'):
            frac = d['fragment_index'] / d['fragment_count']
        frac = max(0.0, min(1.0, frac))

        prefix = ""
        idx, n = info.get('playlist_index'), info.get('n_entries') or info.get('playlist_count')
        if idx and n and n > 1:
            prefix = f"{idx}/{n} · "
            overall = ((idx - 1) + frac) / n
        else:
            overall = frac

        bits = [f"{int(overall * 100)}%"]
        if d.get('speed'):
            bits.append(f"{fmt_bytes(d['speed'])}/s")
        if d.get('eta') is not None:
            bits.append(f"{fmt_eta(d['eta'])} left")
        text = prefix + " · ".join(bits)
        pct = overall * 100
        Clock.schedule_once(lambda dt: self._ui_progress(task, pct, text))

    def _ui_title(self, task):
        if task.row is not None and not task.removed and task.title:
            task.row.title_label.text = task.title[:60]

    def _ui_progress(self, task, pct, text):
        if task.row is None or task.removed or task.status != 'downloading':
            return
        task.row.set_progress(pct, text)

    def download_worker(self, task):
        if task.removed:
            return
        if task.pause.is_set():
            Clock.schedule_once(lambda dt: self._on_task_paused(task))
            return
        Clock.schedule_once(lambda dt: self._on_task_started(task))
        logger = _TaskLogger()
        try:
            opts = self.build_ydl_opts(task, logger)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(task.url, download=True)
            if task.removed:
                self._cleanup_task_dir(task)
                return
            if task.pause.is_set():
                raise _Interrupted()

            expected = None
            entries = info.get('entries') if isinstance(info, dict) else None
            if entries is not None:
                try:
                    expected = len(list(entries)) or None
                except TypeError:
                    expected = None

            files = self._collect_files(task.tmpdir)
            if not files:
                raise RuntimeError(logger.last_error or "Nothing was downloaded")

            Clock.schedule_once(lambda dt: self._on_task_saving(task))
            saved, errors = 0, []
            for fp in files:
                try:
                    self._export_file(fp, task.kind)
                    saved += 1
                except Exception as ex:
                    print('[export]', ex)
                    errors.append(ex)
            if saved == 0:
                raise errors[0] if errors else RuntimeError("Couldn't save the file")
            if not errors:
                self._cleanup_task_dir(task)
            if task.removed:
                self._cleanup_task_dir(task)
                return
            Clock.schedule_once(lambda dt: self._on_task_done(task, saved, expected))
        except Exception as ex:
            if task.removed:
                self._cleanup_task_dir(task)
                return
            if task.pause.is_set() or isinstance(ex, _Interrupted):
                Clock.schedule_once(lambda dt: self._on_task_paused(task))
                return
            raw = logger.last_error or str(ex)
            print('[download failed]', task.url, '->', raw)
            msg, net = friendly_error(raw)
            Clock.schedule_once(lambda dt: self._on_task_failed(task, msg, net))

    def _cleanup_task_dir(self, task):
        shutil.rmtree(task.tmpdir or '', ignore_errors=True)

    def _collect_files(self, folder):
        """Finished media files in a task's staging folder (skips partial
        downloads and leftover per-stream pieces)."""
        out = []
        if not folder or not os.path.isdir(folder):
            return out
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            low = name.lower()
            if not os.path.isfile(path):
                continue
            if '.part' in low or low.endswith(('.ytdl', '.temp', '.tmp')) or FRAGMENT_RE.search(low):
                continue
            out.append(path)
        return out

    # ---- task state callbacks (always run on the main thread) ----

    def _on_task_started(self, task):
        if task.removed or task.pause.is_set():
            return
        self._set_task_state(task, 'downloading')
        task.row.set_info("Starting…")
        self.update_summary()

    def _on_task_paused(self, task):
        if task.removed:
            return
        self._set_task_state(task, 'paused')
        task.row.set_info("Paused — tap Resume to continue")
        self.update_summary()

    def _on_task_saving(self, task):
        if task.removed:
            return
        self._set_task_state(task, 'saving')
        task.row.set_progress(100, "Saving to " + self._save_location_text() + "…")

    def _on_task_done(self, task, saved, expected):
        if task.removed:
            return
        self._set_task_state(task, 'done')
        title = (task.title or self._preview(task.url))[:38]
        text = "Saved to " + self._save_location_text()
        if expected and saved < expected:
            text = f"Saved {saved} of {expected} — some items failed"
        elif saved > 1:
            text = f"Saved {saved} files to " + self._save_location_text()
        task.row.title_label.text = title
        task.row.set_progress(100, text)
        self._record_download(title, task.url, task.kind, saved)
        self._announce_finish(True, title)
        self.update_summary()

    def _on_task_failed(self, task, message, net_failed):
        if task.removed:
            return
        task.net_failed = net_failed
        self._set_task_state(task, 'failed')
        task.row.set_info(message, BAD)
        self._announce_finish(False, f"{(task.title or self._preview(task.url))[:30]} — {message}")
        self.update_summary()

    # ---- exporting finished files to the public Downloads folder ----

    def _export_file(self, filepath, kind):
        name = tidy_filename(os.path.basename(filepath))
        if platform == 'android' and self._sdk >= 29:
            self._export_mediastore(filepath, name, kind)
            try:
                os.remove(filepath)
            except OSError:
                pass
        else:
            self._export_plain(filepath, name)

    def _export_plain(self, filepath, name):
        """Android 9 and below (needs WRITE_EXTERNAL_STORAGE) and desktop testing."""
        if platform == 'android':
            root = '/sdcard/Download'
        else:
            root = os.path.join(os.path.expanduser('~'), 'Downloads')
        dest_dir = os.path.join(root, self.subfolder) if self.subfolder else root
        os.makedirs(dest_dir, exist_ok=True)
        dest = unique_path(os.path.join(dest_dir, name))
        shutil.move(filepath, dest)
        self._scan_media_file(dest)

    def _export_mediastore(self, filepath, name, kind):
        """Android 10+: scoped storage forbids writing straight into
        /sdcard/Download, so insert a row into MediaStore.Downloads and stream
        the file into it. The system indexes it immediately."""
        from jnius import autoclass
        PythonActivity = autoclass('org.kivy.android.PythonActivity')
        ContentValues = autoclass('android.content.ContentValues')
        Downloads = autoclass('android.provider.MediaStore$Downloads')
        Integer = autoclass('java.lang.Integer')
        FileInputStream = autoclass('java.io.FileInputStream')

        resolver = PythonActivity.mActivity.getContentResolver()
        values = ContentValues()
        values.put('_display_name', name)
        values.put('mime_type', guess_mime(name, kind))
        values.put('relative_path', 'Download/' + self.subfolder if self.subfolder else 'Download')
        values.put('is_pending', Integer(1))
        uri = resolver.insert(Downloads.EXTERNAL_CONTENT_URI, values)
        if uri is None:
            raise RuntimeError("Android refused to create the file in Downloads")
        out = resolver.openOutputStream(uri)
        inp = FileInputStream(filepath)
        try:
            try:
                autoclass('android.os.FileUtils').copy(inp, out)
            except Exception:
                # slower fallback: copy in Python-sized chunks
                inp.close()
                with open(filepath, 'rb') as src:
                    while True:
                        chunk = src.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(bytearray(chunk))
        finally:
            try:
                out.flush()
            except Exception:
                pass
            out.close()
            try:
                inp.close()
            except Exception:
                pass
        done = ContentValues()
        done.put('is_pending', Integer(0))
        resolver.update(uri, done, None, None)

    def _scan_media_file(self, filepath):
        """Asks Android's media scanner to index a file written the old way
        (Android 9 and below) so it shows up in Gallery/Files straight away."""
        if platform != 'android' or not filepath or not os.path.exists(filepath):
            return
        try:
            from jnius import autoclass
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            MediaScannerConnection = autoclass('android.media.MediaScannerConnection')
            MediaScannerConnection.scanFile(PythonActivity.mActivity, [filepath], None, None)
        except Exception:
            pass
        try:
            from jnius import autoclass
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            Intent = autoclass('android.content.Intent')
            Uri = autoclass('android.net.Uri')
            JFile = autoclass('java.io.File')
            intent = Intent(Intent.ACTION_MEDIA_SCANNER_SCAN_FILE)
            intent.setData(Uri.fromFile(JFile(filepath)))
            PythonActivity.mActivity.sendBroadcast(intent)
        except Exception:
            pass


if __name__ == "__main__":
    HenxDownloaderApp().run()
