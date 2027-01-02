#!/usr/bin/env python3
"""AirPlay now-playing for SomaBox (prototype).

1. Turn shairport-sync's metadata pipe into a small poll-friendly state object:

       np = NowPlaying()
       np.poll()                  # non-blocking; list of change tags or []
       np.active                  # play stream live (pbeg .. pend)
       np.title, np.artist, np.album, np.art      # art is a PIL.Image or None

2. Draw the AirPlay screen, 480x320, for the prototype's render():

       nowplaying.render_airplay(np)              -> PIL.Image(480, 320)

Standalone:

       python3 prototype/nowplaying.py --raw            # dump every plist item
       python3 prototype/nowplaying.py --preview /tmp/airplay.png
       python3 prototype/nowplaying.py --demo --preview /tmp/airplay.png

Codes handled: core/minm asar asal asgn astm; ssnc PICT pbeg pend conn disc
prmp snam cmod paus prsm prgr.

shairport-sync side: metadata = { enabled = "yes"; include_cover_art = "yes";
pipe_name = "/tmp/shairport-sync-metadata"; } and a build with
--with-metadata --with-metadata-pipe (check `shairport-sync -V`).
"""
from __future__ import annotations

import hashlib
import argparse
import base64
import functools
import os
import plistlib
import re
import select
import sys
import threading
import traceback
import time
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps

W, H = 480, 320

_INK, _MUTED, _DIM = (236, 238, 242), (144, 148, 158), (96, 100, 110)
_ACCENT, _BG, _TILE = (232, 180, 76), (0, 0, 0), (26, 28, 33)
_FONT_DIR = "/usr/share/fonts/truetype/dejavu"


def _s(v):
    if isinstance(v, str):
        return v
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    return ""


def _int(v, d=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d



_ITEM = re.compile(rb"<type>([0-9a-fA-F]+)</type>\s*<code>([0-9a-fA-F]+)</code>\s*<length>(\d+)</length>")
_DATA = re.compile(rb"<data[^>]*>(.*?)</data>", re.S)


def _tag(h):
    """0x73736e63 -> 'ssnc'"""
    return bytes.fromhex(h.decode()).decode("ascii", "replace")


def _b64(data):
    """base64 text (what _parse_item returns on an undecodable payload) -> bytes."""
    try:
        t = re.sub(rb"\s+", b"", bytes(data))
        return base64.b64decode(t + b"=" * (-len(t) % 4))
    except Exception:
        return b""


def _parse_item(doc):
    """One <item> from shairport-sync's metadata pipe -> {type, code, data}.

    The pipe is NOT a plist stream: pipe.c writes
        <item><type>HEX</type><code>HEX</code><length>N</length>
        <data encoding="base64"> ... </data></item>
    with no <?xml>/<plist> wrapper and no closing </plist> anywhere.
    """
    m = _ITEM.search(doc)
    if not m:
        return None
    typ, code, length = _tag(m.group(1)), _tag(m.group(2)), int(m.group(3))
    dm = _DATA.search(doc)
    data = b""
    if dm:
        raw = re.sub(rb"\s+", b"", dm.group(1))
        try:
            data = base64.b64decode(raw + b"=" * (-len(raw) % 4))
        except Exception:
            data = dm.group(1)
    return {"type": typ, "code": code, "data": data[:length] if length else data}


class NowPlaying:
    """State of the AirPlay session, fed by shairport-sync's metadata pipe."""

    def __init__(self, pipe=None, raw=False):
        self.pipe = pipe or os.environ.get("SOMABOX_METADATA_PIPE",
                                           "/tmp/shairport-sync-metadata")
        self.raw = raw                  # print every plist item (debugging)
        self.connected = False          # our end of the pipe is open
        self.client = ""                # IP of the AirPlay 2 client that connected
        self.active = False             # a play stream is live
        self.paused = False
        self.sender = ""                # ssnc/snam  (e.g. "iPhone")
        self.model = ""                 # ssnc/cmod  (e.g. "iPhone14,2")
        self.title = self.artist = self.album = self.genre = ""
        self.prev_title = self.prev_artist = ""     # outgoing track
        self.local_paused = False
        self.epoch = 0                  # bumped when a play stream ends / starts
       # muted by SomaBox (a live stream the app cannot pause)
        self._artist_prev, self._artist_at = "", 0.0  # artist before the last change, when
        self.duration_ms = 0
        self.progress = (0, 0, 0)       # raw start/current/end rtptime (ssnc/prgr)
        self.art = None                 # PIL.Image or None
        self.last_rx = 0.0
        self._fd, self._buf, self._art_key, self._retry_at = None, b"", None, 0.0
        self._ino, self._live_at = None, 0.0
        self._lock, self._tags = threading.Lock(), []
        self._reader_started, self._stop = False, threading.Event()

    # -- pipe ------------------------------------------------------------
    def _open(self):
        now = time.monotonic()
        if now < self._retry_at:
            return False
        try:
            # O_RDWR on a FIFO: we hold the write end too, so read() never
            # returns EOF when shairport-sync restarts (no busy select).
            self._fd = os.open(self.pipe, os.O_RDWR | os.O_NONBLOCK)
        except OSError:
            self._retry_at = now + 2.0      # pipe not there yet; try again later
            return False
        self._buf, self.connected = b"", True
        try:
            self._ino = os.stat(self.pipe).st_ino
        except OSError:
            self._ino = None
        try:
            # A cover is 120-240 KB of XML, far bigger than the 64 KiB default
            # pipe: a write that fills it comes back short, the item loses its
            # tail and the next <item> lands inside the data.
            import fcntl
            size = fcntl.fcntl(self._fd, getattr(fcntl, "F_SETPIPE_SZ", 1031), 1 << 20)
            print("# metadata pipe buffer %d bytes" % size, flush=True)
        except Exception:
            pass
        return True

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd, self.connected, self._ino = None, False, None

    def poll(self, timeout=0.0):
        """Change tags since the last call. A background reader drains the pipe.

        The reader thread is deliberate: the metadata FIFO has to be drained
        whatever the UI is doing, so a slow or wedged render can never cost the
        session its metadata.
        """
        if not self._reader_started:
            self._reader_started = True
            threading.Thread(target=self._reader, daemon=True).start()
        if timeout <= 0:
            with self._lock:
                out, self._tags = self._tags, []
            return out
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._tags:
                    out, self._tags = self._tags, []
                    return out
            if time.monotonic() >= deadline:
                return []
            time.sleep(0.01)

    def _reader(self):
        while not self._stop.is_set():
            try:
                for tag in self._pump(0.2):
                    with self._lock:
                        self._tags.append(tag)
            except Exception:                    # never let one item kill the feed
                traceback.print_exc()
                self.close()
                self._stop.wait(0.5)

    def _pump(self, timeout=0.0):
        """One read + parse pass over the pipe. Returns change tags."""
        out = []
        if self._fd is None and not self._open():
            return out
        try:                                     # re-created/replaced FIFO -> reopen
            ino = os.stat(self.pipe).st_ino
        except OSError:
            self.close()
            return out
        if self._ino is not None and ino != self._ino:
            self.close()
            if not self._open():
                return out
        if not select.select([self._fd], [], [], timeout)[0]:
            return out
        for _ in range(64):                      # drain: empty the pipe, max 4 MB
            try:
                chunk = os.read(self._fd, 1 << 16)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                return out
            if not chunk:
                self.close()
                return out
            self._buf += chunk
        while True:
            end = self._buf.find(b"</item>")
            if end < 0:
                break
            start = self._buf.find(b"<item>")
            if start < 0 or start > end:         # stray bytes: drop and carry on
                self._buf = self._buf[end + 7:]
                continue
            doc, self._buf = self._buf[start:end + 7], self._buf[end + 7:]
            try:
                item = _parse_item(doc)
                if os.environ.get("SOMABOX_PIPE_DEBUG"):
                    if item:
                        print("item %s/%s %d bytes" % (item["type"], item["code"],
                              len(item.get("data") or b"")), flush=True)
                    else:
                        print("unparsed %d bytes head=%r" % (len(doc), doc[:90]), flush=True)
                if not item:
                    print('! unparsed item %d bytes, head=%r' % (len(doc), doc[:90]),
                          file=sys.stderr, flush=True)
                    continue
                if self.raw:
                    d = item["data"]
                    ref = d[:60] if len(d) < 200 else d[:40] + b"...(%d bytes)" % len(d)
                    print(item["type"], item["code"], ref, flush=True)
                tag = self.apply(item)
            except Exception:
                traceback.print_exc()
                continue
            if tag:
                out.append(tag)
        if len(self._buf) > (8 << 20):           # runaway guard (artwork is base64'd)
            self._buf = b""
        return out

    # -- state -----------------------------------------------------------
    def clear(self):
        """Forget the current track (session ended, or a new sender).

        The cover is kept on purpose: it is only drawn while a track or a live
        stream exists, and senders never re-send a picture that has not changed.
        """
        self.title = self.artist = self.album = self.genre = ""
        self.duration_ms, self.progress = 0, (0, 0, 0)

    _LIFECYCLE = ('start', 'end', 'disc', 'conn', 'pause', 'resume')
    _SIG_ATTRS = ('title', 'artist', 'album', 'prev_title', 'prev_artist',
                  'active', 'paused', 'progress', 'client', 'sender')

    def _sig(self):
        return (*(getattr(self, a, None) for a in self._SIG_ATTRS),
                id(self.art) if self.art is not None else 0)

    def apply(self, item):
        """Drop no-op updates: shairport re-sends the block several times per track.

        Lifecycle tags are always forwarded so a take-over can't be swallowed.
        The cover survives a title change: the picture travels separately from the
        text and is not re-sent when it has not changed.
        """
        before, art0 = self._sig(), self.art
        title0, artist0 = self.title, self.artist
        if str(item.get("code", "")) in ("pbeg", "pend", "conn", "disc", "prmp"):
            self.epoch += 1             # stream ended/started: a new epoch
        tag = self._apply_raw(item)
        now = time.monotonic()
        if self.art is not art0:
            self._art_ts = now                       # fresh PICT in this item
        if self.artist != artist0:                   # artist moved: keep what it replaced
            self._artist_prev, self._artist_at = artist0, now
        if self.title and self.title != title0:      # new track: keep the outgoing one
            if not title0:                           # first track of a session
                self.prev_title = self.prev_artist = ""
            else:
                # iOS sends asar before minm, so by the time the title flips
                # self.artist is already the NEW track's.  An artist change
                # within 2 s of the flip is the incoming track's: the outgoing
                # artist is the value it replaced.
                pa = artist0
                if self._artist_at and now - self._artist_at < 2.0:
                    pa = self._artist_prev
                self.prev_title, self.prev_artist = title0, pa
                self._artist_at = 0.0
        return tag if (tag in self._LIFECYCLE or self._sig() != before) else None

    def _apply_raw(self, item):
        typ, code = _s(item.get("type")), _s(item.get("code"))
        raw = item.get("data", b"")
        data = (raw.encode("utf-8", "replace") if isinstance(raw, str)
                else bytes(raw) if isinstance(raw, (bytes, bytearray)) else b"")
        text = data.decode("utf-8", "replace").strip()
        self.last_rx = time.monotonic()

        if typ == "core":
            if code == "minm":
                if not text:                 # empty payload: keep what we have
                    return None
                self.title = text
                return "title"
            if code == "asar":
                if not text:                 # empty payload: keep what we have
                    return None
                self.artist = text
                return "artist"
            if code == "asal":
                if not text:                 # empty payload: keep what we have
                    return None
                self.album = text
                return "album"
            if code == "asgn":
                self.genre = text
            elif code == "astm":
                self.duration_ms = _int(text)
            return None
        if typ != "ssnc":
            return None
        if code in ("pbeg", "pffr", "phbt", "prgr", "arst", "abrt"):
            self._live_at = time.monotonic()
            if not self.paused and not self.active:
                self.active = True
                return "start"
        if code == "PICT":
            return self._set_art(data)
        if code in ("pbeg", "pres"):
            self.active, self.paused = True, False
            return "start"
        if code == "pend":
            # end of a play *sequence*: keep title/artist/art, and a pause stays a pause
            self.active = False
            self._pend_at = time.monotonic()
            return "end"
        if code == "conn":
            self.client = text
            return "conn"
        if code == "disc":
            # AirPlay 2 reports every client disconnect, including auxiliary
            # connections that drop while audio is still flowing: only forget
            # the track once the stream is actually quiet.
            self.client = ""
            if not self.live:
                self.active = False
                self.clear()
            return "disc"
        if code == "prmp":
            if not self.live:
                self.clear()
            return "preempt"
        if code == "snam":
            self.sender = text
            return "sender"
        if code == "cmod":
            self.model = text
        elif code == "paus":
            self.paused = True
            return "pause"
        elif code == "prsm":
            self.active, self.paused = True, False
            return "resume"
        elif code == "prgr":
            p = text.split("/")
            if len(p) == 3:
                self.progress = tuple(_int(v) for v in p)
        return None

    @property
    def live(self):
        """Audio is flowing: pbeg/active, or progress/stats items still arriving."""
        if self.active:
            return True
        return self._live_at > 0 and time.monotonic() - self._live_at < 6.0

    def _set_art(self, data):
        if not data:
            return None                       # empty PICT: keep the cover we have
        key = hashlib.blake2b(data, digest_size=16).hexdigest()   # whole payload, not len+ends
        if key == self._art_key and self.art is not None:
            print("art same %s (%d bytes) skipped" % (key[:12], len(data)),
                  file=sys.stderr, flush=True)
            return None
        im = None
        for raw in (data, _b64(data)):        # JPEG/PNG bytes, or base64 text as left by _parse_item
            if not raw:
                continue
            try:
                im = Image.open(BytesIO(raw))
                im.load()
                break
            except Exception:
                im = None
        if im is None:
            print("! art undecodable: %d bytes, head=%r" % (len(data), data[:12]),
                  file=sys.stderr, flush=True)
            return None
        self.art, self._art_key = im.convert("RGB"), key
        print("art %s %d bytes -> %dx%d" % (key[:12], len(data), self.art.width, self.art.height),
              file=sys.stderr, flush=True)
        try:                                   # keep the newest cover, for eyeballing
            self.art.save("/tmp/somabox-art-last.jpg", "JPEG")
        except Exception:
            pass
        return "art"

# -- rendering -----------------------------------------------------------
@functools.lru_cache(maxsize=32)
def _font(px, bold=False):
    path = os.path.join(_FONT_DIR, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")
    try:
        return ImageFont.truetype(path, px)
    except OSError:
        try:
            return ImageFont.load_default(size=px)
        except TypeError:
            return ImageFont.load_default()


def _clip(d, s, font, maxw):
    """Shorten with an ellipsis until it fits maxw pixels."""
    if d.textlength(s, font=font) <= maxw:
        return s
    s = s.rstrip() + "…"
    while len(s) > 1 and d.textlength(s, font=font) > maxw:
        s = s[:-2].rstrip() + "…"
    return s


def _wrap(d, text, font, maxw, max_lines=2):
    words = (text or "").split()
    lines = []
    for w in words:
        if lines and d.textlength(f"{lines[-1]} {w}", font=font) <= maxw:
            lines[-1] = f"{lines[-1]} {w}"
        else:
            lines.append(w)
    if len(lines) > max_lines:
        lines = lines[:max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    return [_clip(d, ln, font, maxw) for ln in lines]


def _placeholder(size, art=None):
    """Square tile shown when the sender sends no artwork."""
    if art is not None:
        try:
            im = Image.open(art) if isinstance(art, str) else art
            return ImageOps.fit(im.convert("RGB"), (size, size), Image.LANCZOS)
        except Exception:
            pass
    tile = Image.new("RGB", (size, size), _TILE)
    d = ImageDraw.Draw(tile)
    d.rectangle([0, 0, size - 1, size - 1], outline=(44, 47, 54),
                width=max(1, size // 112))
    g = _font(max(28, size // 3), bold=True)
    bb = d.textbbox((0, 0), "♪", font=g)
    d.text(((size - (bb[2] - bb[0])) / 2 - bb[0],
            (size - (bb[3] - bb[1])) / 2 - bb[1]), "♪", font=g, fill=(64, 68, 78))
    return tile



def _has_track(np):
    """True once any now-playing field has arrived, regardless of a live stream."""
    return bool(np.title or np.artist or np.album or np.art is not None)


CARD_PAD, CARD_ART = 16, 150
CARD_X = CARD_PAD + CARD_ART + CARD_PAD          # right column x = 182
CARD_W = W - CARD_X - CARD_PAD                   # right column width = 282


def _person(d, x, y, col):
    """Tiny 'listeners' glyph: head + shoulders, text height."""
    d.ellipse([x + 2, y + 1, x + 8, y + 7], fill=col)
    d.pieslice([x - 1, y + 6, x + 11, y + 22], 180, 360, fill=col)


def _spaced(s):
    """Eyebrow heading: one space between characters (manual tracking)."""
    return " ".join(s)


def draw_card(img, badge, art=None, *, title="", artist="", album="",
              sub="", status="", live=False, listeners=None, placeholder=None,
              prev_title="", prev_artist="", eyebrow="NOW PLAYING"):
    """Unified now-playing card for SomaFM and AirPlay.

    Left: artwork (150x150, both sources), optional sub-line underneath
    (station name on SomaFM, sender on AirPlay). Right: title / artist /
    album. Bottom-left: status dot + text, then person glyph + listener count
    when known. Bottom-right: source badge, same round-rect on both screens.
    """
    w, h = img.size
    d = ImageDraw.Draw(img)
    a = CARD_ART

    if art is not None:
        tile = ImageOps.fit(art.convert("RGB"), (a, a), Image.LANCZOS)
    else:
        tile = _placeholder(a, placeholder)
    mask = Image.new("L", (a, a), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, a - 1, a - 1), 14, fill=255)
    img.paste(tile, (CARD_PAD, CARD_PAD), mask)

    if sub:
        sf = _font(14)
        for i, ln in enumerate(_wrap(d, sub, sf, a, 2)):
            d.text((CARD_PAD, CARD_PAD + a + 8 + i * 18), ln, font=sf, fill=_MUTED)

    f_t, f_a, f_l, f_e = _font(26, True), _font(20), _font(15), _font(12)
    y = CARD_PAD - 8
    if eyebrow:
        d.text((CARD_X, y), _spaced(eyebrow), font=f_e, fill=_DIM)
        y += 16
    for ln in _wrap(d, title or "", f_t, CARD_W, 3):
        d.text((CARD_X, y), ln, font=f_t, fill=_INK)
        y += 31
    if artist:
        y += 2
        for ln in _wrap(d, artist, f_a, CARD_W, 2):
            d.text((CARD_X, y), ln, font=f_a, fill=_MUTED)
            y += 25
    if album:
        y += 2
        for ln in _wrap(d, album, f_l, CARD_W, 2):
            d.text((CARD_X, y), ln, font=f_l, fill=_DIM)
            y += 19
    if prev_title:
        y += 10
        d.line((CARD_X, y, CARD_X + 120, y), fill=(52, 54, 64), width=1)
        y += 10
        d.text((CARD_X, y), _spaced("PREVIOUS TRACK"), font=f_e, fill=_DIM)
        y += 16
        prev = prev_title if not prev_artist else "%s \u2014 %s" % (prev_artist, prev_title)
        d.text((CARD_X, y), _clip(d, prev, f_l, CARD_W), font=f_l, fill=_DIM)

    fy = h - 34                                    # status row, bottom-left
    d.ellipse([CARD_PAD, fy + 4, CARD_PAD + 8, fy + 12], fill=_ACCENT if live else _DIM)
    f_s = _font(14)
    d.text((CARD_PAD + 14, fy), status, font=f_s, fill=_MUTED if live else _DIM)
    if listeners is not None:
        lx = CARD_PAD + 14 + int(d.textlength(status, font=f_s)) + 18
        _person(d, lx, fy + 1, _DIM)
        d.text((lx + 15, fy), f"{listeners:,}", font=f_s, fill=_DIM)

    bf = _font(15, True)                           # source badge, bottom-right
    bw = d.textlength(badge, font=bf) + 22
    d.rounded_rectangle((w - bw - 14, h - 42, w - 14, h - 12), 8, fill=(34, 34, 44))
    d.text((w - 14 - bw / 2, h - 27), badge, font=bf, fill=_ACCENT, anchor="mm")


def render_airplay(np, size=(W, H), placeholder=None):
    """AirPlay screen - identical card to SomaFM (draw_card)."""
    img = Image.new("RGB", size, _BG)
    fresh = np.active or (time.monotonic() - getattr(np, "_pend_at", 0.0) < 2.5)
    lp = bool(getattr(np, "local_paused", False))   # we muted a live stream the app cannot pause
    live = fresh and not np.paused and not lp
    status = (("Paused" if (np.paused or lp) else "Playing") if fresh
              else ("Connected, idle" if np.client else "No session"))

    has = _has_track(np) or np.active
    draw_card(img, "AirPlay",
              np.art if (np.art is not None and has) else None,
              title=(np.title or "Untitled") if has else "Nothing playing",
              artist=(np.artist or "") if has else (np.sender or "Connect from a phone or computer"),
              album=(np.album or "") if has else "",
              sub=(np.sender or "") if has else "",
              status=status, live=live, placeholder=placeholder,
              prev_title=getattr(np, "prev_title", "") if has else "",
              prev_artist=getattr(np, "prev_artist", "") if has else "",
              eyebrow="NOW PLAYING" if has else "")
    return img


# -- standalone ----------------------------------------------------------
def _demo_tracks():
    palette = [(176, 92, 62), (58, 108, 168), (72, 138, 98), (148, 82, 146)]
    tracks = [("Sinnerman", "Nina Simone", "Pastel Blues"),
              ("Teardrop", "Massive Attack", "Mezzanine"),
              ("O Superman", "Laurie Anderson", "Big Science"),
              ("", "", "")]                       # a sender with no metadata
    out = []
    for i, (t, ar, al) in enumerate(tracks):
        art = None
        if t:
            art = Image.new("RGB", (512, 512), palette[i % len(palette)])
            dd = ImageDraw.Draw(art)
            dd.text((48, 60), t[:1].upper(), font=_font(300, bold=True),
                    fill=(250, 250, 250))
        out.append({"title": t, "artist": ar, "album": al, "art": art})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="AirPlay now-playing reader / renderer")
    ap.add_argument("--pipe", default=None,
                    help="metadata pipe (default $SOMABOX_METADATA_PIPE or "
                         "/tmp/shairport-sync-metadata)")
    ap.add_argument("--raw", action="store_true", help="print every plist item")
    ap.add_argument("--preview", metavar="PNG", help="re-render to this file on change")
    ap.add_argument("--placeholder", metavar="PNG", help="image used when no artwork arrives")
    ap.add_argument("--art-out", metavar="PNG", help="save each received cover here")
    ap.add_argument("--demo", action="store_true", help="fake tracks, no pipe, no phone")
    ap.add_argument("--seconds", type=float, default=0.0, help="exit after N s (0 = forever)")
    a = ap.parse_args(argv)

    np = NowPlaying(a.pipe, raw=a.raw)
    deadline = time.monotonic() + a.seconds if a.seconds else None

    def show(tag):
        print(f"{time.strftime('%H:%M:%S')} {tag:<7} active={int(np.active)} "
              f"{np.artist or '-'} | {np.album or '-'} | {np.title or '-'}"
              + (f" | art {np.art.width}x{np.art.height}" if np.art else ""),
              flush=True)
        if a.preview:
            render_airplay(np, placeholder=a.placeholder).save(a.preview)
        if a.art_out and np.art is not None:
            np.art.save(a.art_out)

    if a.demo:
        for tr in _demo_tracks():
            np.clear()
            np.active, np.sender = True, "iPhone"
            np.title, np.artist = tr["title"], tr["artist"]
            np.album, np.art = tr["album"], tr["art"]
            show("demo")
            time.sleep(1.0)
        np.active = False
        np.clear()
        show("end")
        return 0

    print(f"# listening on {np.pipe}", flush=True)
    try:
        while True:
            for tag in np.poll(0.2):
                show(tag)
            if deadline and time.monotonic() > deadline:
                break
    except KeyboardInterrupt:
        pass
    finally:
        np.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
