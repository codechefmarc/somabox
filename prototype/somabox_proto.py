#!/usr/bin/env python3
"""
somabox_proto.py — Phase 2 prototype: state machine + 480x320 renderer.

Behaviour is no longer hardcoded: dwell, long-press, menu idle, view/sort/genre
and the DAC card all come from config.py -> /etc/somabox/settings.json.
Change them with `python3 config.py set ...`, from the knob menu (view/sort
persist), or later from the web page — no code edits, no restarts.

  python3 somabox_proto.py --live --stdin
  python3 somabox_proto.py --live --demo --snapshot frames/
  python3 somabox_proto.py --live --evdev /dev/input/by-id/usb-Keychron_...
  python3 somabox_proto.py --settings /tmp/bench.json --live --stdin   # sandbox
"""
from __future__ import annotations

import argparse, json, os, re, select, sys, time, zlib
from functools import lru_cache
import nowplaying as NP
import subprocess
import io, queue, threading, urllib.request
import threading, urllib.request

from PIL import Image, ImageDraw, ImageFont, ImageOps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as C

cfg = None                      # created in main(); honours --settings / $SOMABOX_SETTINGS


def dwell():      return cfg.get("ui.dwell_ms") / 1000.0

IDLE_BACK = 30.0                # silent return to Now Playing (never commits)
def long_press(): return cfg.get("ui.long_press_ms") / 1000.0
def menu_idle():  return cfg.get("ui.menu_idle_s")


W, H = 480, 320                 # the real panel. HDMI is a scaled copy of this.

CW, CCW, PRESS, HOLD = "cw", "ccw", "press", "hold"

BG, FG, DIM, ACCENT = (13, 13, 17), (238, 238, 242), (140, 142, 156), (255, 176, 64)
TILES = [(214, 110, 44), (58, 132, 196), (168, 78, 138), (64, 152, 112),
         (196, 158, 58), (114, 104, 196), (188, 72, 72)]

SORTS = ("popularity", "az", "genre", "featured", "starred")
VIEWS = ("all", "favorites", "genre")
LABEL = {"all": "All", "favorites": "Favorites", "genre": "Genre",
         "popularity": "Popularity", "az": "A\u2013Z", "featured": "Featured",
         "starred": "Starred", "somafm": "SomaFM", "airplay": "AIRPLAY"}

FIXTURE = [
    dict(id="groovesalad", title="Groove Salad", genre="ambient|electronic", listeners=1552, featured=0, listening="Kalabi - Inside The Sun"),
    dict(id="dronezone", title="Drone Zone", genre="ambient", listeners=1204, featured=0, listening="Astral Navigator - Deep Field"),
    dict(id="spacestation", title="Space Station Soma", genre="ambient|electronic", listeners=643, featured=0, listening="Eguana - Frozen Light"),
    dict(id="beatblender", title="Beat Blender", genre="electronic|chill", listeners=812, featured=0, listening="Lemonade - Perfect Blue"),
    dict(id="lush", title="Lush", genre="chill|electronic", listeners=934, featured=0, listening="Rameses B - Open Skies"),
    dict(id="defcon", title="DEF CON Radio", genre="electronic", listeners=498, featured=0, listening="C418 - Minecraft"),
    dict(id="secretagent", title="Secret Agent", genre="lounge|chill", listeners=377, featured=0, listening="Kraak & Smaak - Squeeze Me"),
    dict(id="u80s", title="Underground 80s", genre="80s|rock", listeners=521, featured=0, listening="The Cure - A Forest"),
    dict(id="indiepop", title="Indie Pop Rocks!", genre="indie|pop", listeners=288, featured=0, listening="Belle & Sebastian - Piazza"),
    dict(id="christmas", title="Christmas Lounge", genre="chill|holiday", listeners=110, featured=5, listening="Vince Guaraldi - Christmas Time"),
]


# ── data ────────────────────────────────────────────────────────────────
def load_stations(live=False):
    if live:
        try:
            import urllib.request
            req = urllib.request.Request("https://somafm.com/channels.json",
                                         headers={"User-Agent": "SomaBox/0.1 (prototype)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                chans = json.load(r)["channels"]
            print(f"# live: {len(chans)} stations", file=sys.stderr)
            return [dict(id=c["id"], title=c["title"], genre=c.get("genre") or "",
                         listeners=int(c.get("listeners") or 0),
                         featured=int(c.get("featured") or 0),
                         listening=str(c.get("lastPlaying") or ""),
                         image=str(c.get("largeimage") or c.get("image") or ""),
                         stream=next((p["url"] for p in c.get("playlists", [])
                                      if p.get("format") == "aac"), ""))
                    for c in chans]
        except Exception as e:
            print(f"! live fetch failed ({e}); using fixture", file=sys.stderr)
    return [dict(s, stream=s.get("stream", "")) for s in FIXTURE]


def sort_key(s, mode, star_order):
    if mode == "az":       return (s["title"].lower(),)
    if mode == "genre":    return (s["genre"].split("|")[0], s["title"].lower())
    if mode == "featured": return (s["featured"] or 99, s["title"].lower())
    if mode == "starred":  return (star_order.get(s["id"], 999),)
    return (-s["listeners"], s["title"].lower())


# ── station artwork (channels.json largeimage, cached on disk) ──────────
ART = 150                       # the tile is 150x150 in the 480x320 frame


def _art_dir():
    d = os.environ.get("SOMABOX_ART_DIR")
    if d:
        return d
    try:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        home = os.path.expanduser("~")
    return os.path.join(home, ".cache", "somabox", "art")


def _square(im):
    """cover-fit to ARTxART, compositing transparency onto the panel colour."""
    im = im.convert("RGBA")
    bg = Image.new("RGBA", im.size, BG + (255,))
    return ImageOps.fit(Image.alpha_composite(bg, im).convert("RGB"),
                        (ART, ART), Image.LANCZOS)


@lru_cache(maxsize=32)
def _round_mask(size, radius):
    if isinstance(size, (tuple, list)):        # art.size is (w, h)
        size = min(size)
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size - 1, size - 1), radius, fill=255)
    return m


class ArtCache:
    """Station logos: fetched once in the background, decoded once, kept in ~/.cache."""

    RETRY = 300.0                       # seconds before re-trying a failed download

    def __init__(self, stations):
        self.dir = _art_dir()
        try:
            os.makedirs(self.dir, exist_ok=True)
        except OSError:
            self.dir = ""
        self.urls = {s["id"]: (s.get("image") or "") for s in stations}
        self.images = {}                # sid -> PIL.Image (ART x ART)
        self._small = {}                # (sid, size) -> thumbnail
        self._asked = {}                # sid -> time of the last fetch attempt
        self._q = queue.Queue()
        self._new = []                  # sids that landed since take()
        self._lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True).start()

    def path(self, sid):
        return os.path.join(self.dir, sid + ".png")

    def get(self, sid):
        """Image for a station, or None. Never blocks: a miss queues a download."""
        im = self.images.get(sid)
        if im is not None:
            return im
        if self.dir and os.path.exists(self.path(sid)):
            try:
                with Image.open(self.path(sid)) as f:
                    im = f.convert("RGB")
                with self._lock:
                    self.images[sid] = im
                return im
            except Exception:
                pass
        url = self.urls.get(sid) or ""
        asked = self._asked.get(sid)
        if url and (asked is None or time.monotonic() - asked > self.RETRY):
            self._asked[sid] = time.monotonic()
            self._q.put((sid, url))
        return None

    def thumb(self, sid, size):
        """Cached size x size logo copy, or None while it is still loading."""
        im = self.get(sid)
        if im is None:
            return None
        sm = self._small.get((sid, size))
        if sm is None:
            sm = im.resize((size, size), Image.LANCZOS)
            self._small[(sid, size)] = sm
        return sm

    def take(self):
        """True once if anything landed since the previous call (drives a redraw)."""
        with self._lock:
            got, self._new = self._new, []
        return bool(got)

    def _worker(self):
        while True:
            sid, url = self._q.get()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "SomaBox/0.1 (prototype)"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = r.read()
                with Image.open(io.BytesIO(data)) as f:
                    im = _square(f)
                with self._lock:
                    self.images[sid] = im
                    self._new.append(sid)
                if self.dir:
                    tmp = self.path(sid) + ".tmp"
                    im.save(tmp, "PNG")
                    os.replace(tmp, self.path(sid))
            except Exception as e:
                print(f"! artwork {sid}: {e}", file=sys.stderr)


# ── status file the web page reads (no IPC, no SD writes) ───────────────
def publish_state(app):
    try:
        os.makedirs(C.RUN, exist_ok=True)
        st = app.candidate()
        data = {"ts": int(time.time()), "mode": app.mode, "source": app.source,
                "station": st["id"] if st else None,
                "title": st["title"] if st else None,
                "listeners": st["listeners"] if st else 0,
                "view": app.view, "sort": app.sort}
        tmp = os.path.join(C.RUN, "state.json.tmp")
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, os.path.join(C.RUN, "state.json"))
    except OSError:
        pass                       # bench/laptop: no /run/somabox, not an error


def split_track(s):
    """'Artist - Title' -> (artist, title); SomaFM uses a hyphen or an em dash."""
    for sep in (" \u2014 ", " - ", " \u2013 "):
        if sep in s:
            a, _, t = s.partition(sep)
            return a.strip(), t.strip()
    return "", s.strip()


class TrackPoller(threading.Thread):
    """Ask somafm.com what the current channel is playing, every `every` seconds."""

    URL = "https://somafm.com/songs/{}.json"

    def __init__(self, app, every=20.0, timeout=6.0):
        super().__init__(daemon=True)
        self.app, self.every, self.timeout = app, every, timeout
        self.result = None                    # (station_id, "Artist - Title")
        self._wake = threading.Event()

    def run(self):
        while not self._wake.wait(self.every):
            try:
                self.result = self.fetch()
            except Exception:
                pass

    def fetch(self):
        if (self.app.source != "somafm"
                or getattr(self.app, "mode", "") == "standby"):
            return None
        sid = self.app.current
        req = urllib.request.Request(self.URL.format(sid),
                                     headers={"User-Agent": "SomaBox/0.1 (prototype)"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = json.load(r)
        songs = data.get("songs") if isinstance(data, dict) else data
        if not isinstance(songs, list) or not songs or not isinstance(songs[0], dict):
            return None
        song = songs[0]
        a = str(song.get("artist") or "").strip()
        t = str(song.get("title") or "").strip()
        if not (a or t):
            return None
        return sid, (f"{a} - {t}" if a else t)

    def take(self):
        got, self.result = self.result, None
        return got


# ── player (stub; mpv behind --audio) ───────────────────────────────────
class Player:
    def __init__(self, audio=False):
        self.audio, self.proc = audio, None

    def play(self, st):
        print(f"\u25b6 {st['title']}  ({st['listeners']} listening)", flush=True)
        if not self.audio:
            return
        import subprocess
        self.stop()
        card = cfg.get("audio.dac_card")          # read at use: next play() picks it up
        self.proc = subprocess.Popen(
            ["mpv", "--no-video", "--really-quiet",
             f"--audio-device=alsa/plughw:CARD={card}", st["stream"]])

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc = None
            print("\u25a0 stopped", flush=True)


PAUSE_DIM, PAUSE_SLEEP, DIM_BLEND = 60.0, 30.0, 0.62
AP_PROBE = 0.7                     # s to wait for the phone to report paused before muting


def mixer_args(card, name, mute, alt=False):
    """amixer argv for one control - ONE command token, never two.

    "sset PCM mute on" is parsed as `mute` THEN `on`: the last token wins, which
    is why it left the control UNMUTED.  "off"/"on" are the forms this box is
    proven to honour; "mute"/"unmute" is the fallback.
    """
    if alt:
        tok = "mute" if mute else "unmute"
    else:
        tok = "off" if mute else "on"
    return ["amixer", "-c", str(card), "sset", name, tok]


def mixer_state(out):
    """True = muted, False = unmuted, None = this control shows no switch."""
    if "[off]" in out:
        return True
    if "[on]" in out:
        return False
    return None
COUNTDOWN_BLEND = 0.10            # extra darkening while the standby countdown runs   # paused -> dim -> standby

# ── the state machine ───────────────────────────────────────────────────
class App:
    def __init__(self, stations, player):
        self.stations, self.player = stations, player
        self.favs = self._load_favs()
        self.view = cfg.get("ui.view")
        self.sort = cfg.get("ui.sort")
        self.genre = cfg.get("ui.genre") or None
        if self.view == "favorites":
            self.sort = "starred"
        self.source = "somafm"
        self.mode = "playing"
        self.menu_from = None            # mode the menu was opened from
        self.paused = False
        self._kids = []
        self.paused_at, self.dimmed = 0.0, False
        self.ap_paused_at = 0.0
        self._cd_sec = None
        self.sub = None
        self._opt_cache = {}
        self.suppress_until = 0.0        # ignore an AirPlay take-over until then
        self.list, self.idx = [], 0
        self.current = None              # set from the sorted list below, not the feed's first entry
        self.deadline, self.rows, self.row, self.backup = 0.0, [], 0, None
        self.last_input = 0.0                    # last knob event, for IDLE_BACK
        self.ap_muted, self._ap_probe, self._ctl = False, 0.0, None
        self._mute_epoch, self._mix_try = 0, 0.0
        self.prev_track, self.prev_artist = "", ""     # card "Previous track"
        self.refresh()                   # sorts by ui.view / ui.sort (popularity by default)
        if self.list:                    # start on the top of the list
            self.current = self.list[0]["id"]
            self.idx = 0
        cfg.subscribe(self.on_config)

    # --- settings changed elsewhere (web page, `config.py set`, another process)
    def on_config(self, key, value):
        if key == "ui.view" and value != self.view:
            self.view = value
            if value == "favorites" and self.sort != "starred":
                self.sort = "starred"
                cfg.set("ui.sort", "starred")
            elif value != "favorites" and self.sort == "starred":
                self.sort = "popularity"
                cfg.set("ui.sort", "popularity")
            if value == "genre" and not self.genre:
                g = self.genres()
                self.genre = g[0] if g else None
                cfg.set("ui.genre", self.genre or "")
            self.build_rows()
            self.refresh()
        elif key == "ui.sort" and value != self.sort:
            self.sort = value
            self.refresh()
        elif key == "ui.genre" and (value or None) != self.genre:
            self.genre = value or None
            self.refresh()

    # --- favorites: ordered by when they were starred, never by feed order
    def _load_favs(self):
        try:
            with open(C.FAVS) as f:
                return json.load(f)
        except Exception:
            try:
                with open(os.path.expanduser("~/.somabox-favorites.json")) as f:
                    return json.load(f)
            except Exception:
                return []

    def _save_favs(self):
        for path in (C.FAVS, os.path.expanduser("~/.somabox-favorites.json")):
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.favs, f)
                os.replace(tmp, path)
                return
            except OSError:
                continue

    def note_track(self, listening):
        """A new track on the current station: keep the outgoing one for the card."""
        artist, title = split_track(listening or "")
        if title:
            self.prev_track, self.prev_artist = title, artist

    def toggle_fav(self):
        if self.current in self.favs:
            self.favs.remove(self.current)
        else:
            self.favs.append(self.current)
        self._save_favs()
        if self.view == "favorites":
            self.refresh()

    # --- derived list
    def refresh(self):
        star = {sid: i for i, sid in enumerate(self.favs)}
        items = self.stations
        if self.view == "favorites":
            items = [s for s in items if s["id"] in star]
        elif self.view == "genre" and self.genre:
            items = [s for s in items if self.genre in s["genre"].split("|")]
        self.list = sorted(items, key=lambda s: sort_key(s, self.sort, star))
        ids = [s["id"] for s in self.list]
        if self.current in ids:
            self.idx = ids.index(self.current)
        elif self.list:
            self.idx = 0

    def candidate(self):
        return self.list[self.idx] if self.list else None

    def _scrub(self, step, now):
        if not self.list:
            return
        self.idx = (self.idx + step) % len(self.list)
        self.mode, self.deadline = "scrubbing", now + dwell()

    def commit(self, now):
        st = self.candidate()
        if st and st["id"] != self.current:
            old = next((x for x in self.stations if x["id"] == self.current), None)
            if old and old.get("listening"):
                self.note_track(old["listening"])
            self.current, self.deadline = st["id"], 0.0
            self.player.play(st)
        self.mode = "playing"

    def standby(self):
        self.mode = "standby"
        self.unmute()                    # never leave the DAC muted across a sleep
        self.paused, self.paused_at, self.dimmed = False, 0.0, False
        self.ap_paused_at = 0.0
        self.player.stop()
        if self.source == "airplay":        # phone side: stop streaming too
            self._dbus("org.gnome.ShairportSync.DropSession")

    def wake(self, now):
        self.poke_listeners()            # standby -> wake: counts may be hours old
        self.ap_paused_at, self.dimmed = 0.0, False
        if self.source == "airplay":
            self.mode = "airplay"
            return
        self.mode = "playing"
        self._resume_somafm()            # standby stopped mpv; start it again

    def poke_listeners(self, min_gap=300.0):
        """Refresh listener counts from channels.json, in the background.
        At most one request per `min_gap` seconds (wake is the trigger; the
        main loop picks the result up via self.listener_dirty)."""
        now = time.monotonic()
        if now - getattr(self, "_listeners_at", 0.0) < min_gap:
            return
        self._listeners_at = now

        def go():
            try:
                req = urllib.request.Request(
                    "https://somafm.com/channels.json",
                    headers={"User-Agent": "SomaBox/0.1 (prototype)"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    chans = json.load(r).get("channels") or []
                by_id = {str(c.get("id")): c.get("listeners") for c in chans
                         if isinstance(c, dict) and c.get("id")}
                changed = False
                for st in self.stations:
                    v = by_id.get(st["id"])
                    if v is None or str(v).strip() == "":
                        continue
                    try:
                        n = int(str(v).replace(",", "").strip())
                    except ValueError:
                        continue
                    if n != st["listeners"]:
                        st["listeners"], changed = n, True
                if changed:
                    self.listener_dirty = True       # main loop redraws
            except Exception:
                pass                              # offline: keep the old numbers
        threading.Thread(target=go, daemon=True).start()

    # --- menu
    def genres(self):
        return sorted({g for s in self.stations for g in s["genre"].split("|") if g})

    # -- AirPlay-aware menu --------------------------------------------
    _AIRPLAY_ROWS = [
        {"kind": "choice", "key": "source", "label": "Source"},
        {"kind": "action", "key": "standby", "label": "Standby"},
    ]
    _DEST, _OBJ = "org.gnome.ShairportSync", "/org/gnome/ShairportSync"

    # -- transport / menu helpers ---------------------------------------
    def open_menu(self, now, origin=None):
        self.menu_from = origin or self.mode
        self.last_input = now            # the menu opens on a knob event
        self.row = 0
        self.build_rows()
        if self.rows and self.rows[0].get("key") == "back" and len(self.rows) > 1:
            self.row = 1                     # start on the first real option
        self.mode, self.deadline = "menu_list", now + menu_idle()

    def toggle_pause(self, now):
        if self.source == "airplay":
            self.airplay_press(now)           # music: the phone pauses. radio: we mute
            return
        self.paused = not self.paused
        self.paused_at = now if self.paused else 0.0
        self.dimmed = False
        if self.paused:
            fn = getattr(self.player, "pause", None)
            if callable(fn):
                try:
                    fn(); return
                except Exception:
                    pass
            try:
                self.player.stop()
            except Exception:
                pass
        else:
            for name in ("resume", "unpause"):
                fn = getattr(self.player, name, None)
                if callable(fn):
                    try:
                        fn(); return
                    except Exception:
                        pass
            self._resume_somafm()

    def open_sub(self, key, now):
        opts = self._options(key)
        self.backup = getattr(self, key, None)
        if key == "view":
            self.backup = self.view
        if opts:
            cur = self.value(key) if key != "source" else (
                "AirPlay" if self.source == "airplay" else "SomaFM")
            if cur in opts:                   # rotate so the current value is first
                i = opts.index(cur)
                opts = opts[i:] + opts[:i]
            else:
                opts = None
        if not opts or len(opts) < 2:
            self.mode, self.deadline = "menu_edit", now + menu_idle()
            return
        self.sub = {"key": key, "opts": opts, "idx": 0}
        self.mode, self.deadline = "menu_sub", now + menu_idle()

    def _options(self, key):
        """Options come from the row definitions - nothing is probed."""
        if key == "source":
            return ["SomaFM", "AirPlay"]
        if key == "view":
            return [LABEL.get(v, v) for v in VIEWS]
        if key == "sort":
            return [LABEL.get(v, v) for v in SORTS]
        if key == "genre":
            return list(self.genres())
        return []

    def set_choice(self, key, value):
        """Apply a menu choice directly (no stepping) and persist it."""
        if key == "view":
            self.view = value
            cfg.set("ui.view", value)
            if value == "favorites":
                self.sort = "starred"; cfg.set("ui.sort", "starred")
            elif self.sort == "starred":
                self.sort = "popularity"; cfg.set("ui.sort", "popularity")
            if value == "genre" and not self.genre:
                g = self.genres()
                self.genre = g[0] if g else None
                cfg.set("ui.genre", self.genre or "")
            self.build_rows()
        elif key == "sort":
            self.sort = value; cfg.set("ui.sort", value)
        elif key == "genre":
            self.genre = value or None; cfg.set("ui.genre", value or "")
        self.refresh()

    def apply_opt(self, now):
        sub = self.sub
        if not sub or not sub.get("opts"):
            return
        key = sub["key"]
        label = sub["opts"][max(0, min(sub["idx"], len(sub["opts"]) - 1))]
        self.sub = None
        if key == "source":                    # swap source -> straight to its screen
            want = "airplay" if label == "AirPlay" else "somafm"
            if want != self.source:
                self.set_source(want, now)
            self.menu_from, self.deadline = None, 0.0
            self.mode = "airplay" if self.source == "airplay" else "playing"
            return
        raw = next((k for k, v in LABEL.items() if v == label), label)
        try:
            self.set_choice(key, raw)
        except Exception:
            pass
        self.build_rows()
        self.mode, self.deadline = "menu_list", now + menu_idle()

    def build_rows(self, *a, **k):
        if self.source == "airplay":
            rows = [dict(r) for r in self._AIRPLAY_ROWS]
        else:
            r = self._build_rows_base(*a, **k)
            rows = list(r) if isinstance(r, list) else list(self.rows)
        if not any(x.get("key") == "back" for x in rows):
            rows.insert(0, {"kind": "back", "key": "back", "label": "Back"})
        self.rows = rows
        self.row = max(0, min(self.row, len(rows) - 1))

    def value(self, key, *a, **k):
        if key == "source":
            return "AirPlay" if self.source == "airplay" else "SomaFM"
        return self._value_base(key, *a, **k)

    def step_value(self, key, d, *a, **k):
        if key == "source":
            return self.set_source("somafm" if self.source == "airplay" else "airplay")
        return self._step_value_base(key, d, *a, **k)

    def set_source(self, name, now=None):
        if name == self.source:
            return
        now = time.monotonic() if now is None else now
        self.paused = False
        self.force_unmute()             # a local mute never crosses a source change
        if name == "airplay":
            self.player.stop()
            self.suppress_until = 0.0
            self.source, self.mode = "airplay", "airplay"
        else:
            self.source, self.mode = "somafm", "playing"
            self.suppress_until = now + 12.0
            self._dbus("org.gnome.ShairportSync.DropSession")
            self._resume_somafm()

    def _dbus(self, member, background=True):
        cmd = ["dbus-send", "--system", "--print-reply", "--type=method_call",
               "--dest=" + self._DEST, self._OBJ, member]
        self._kids = [k for k in getattr(self, "_kids", []) if k.poll() is None]
        try:
            if background:
                self._kids.append(subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            else:
                subprocess.run(cmd, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=1.5)
        except Exception:
            pass

    def airplay_remote(self, cmd):
        """PlayPause / Next / Previous -> the sending device (iPhone)."""
        self._dbus("org.gnome.ShairportSync.RemoteControl." + cmd)

    def _mixer_controls(self):
        """Controls on the DAC card: shairport-sync's own first, then the rest."""
        card = str(cfg.get("audio.dac_card") or "0")
        names = []
        try:
            m = re.search(r'mixer_control_name\s*=\s*"([^"]+)"',
                          open("/etc/shairport-sync.conf").read())
            if m:
                names.append(m.group(1))
        except Exception:
            pass
        try:
            out = subprocess.run(["amixer", "-c", card, "scontrols"],
                                 capture_output=True, text=True, timeout=2).stdout
        except Exception as e:
            print("# mixer: amixer failed: %s" % e, file=sys.stderr, flush=True)
            out = ""
        for line in out.splitlines():
            if line.startswith("Simple mixer control") and "'" in line:
                n = line.split("'")[1]
                if n not in names:
                    names.append(n)
        return card, names

    def _mixer(self, mute):
        """Mute/unmute the DAC.  True only if the control reads back in the
        requested state, so the screen can never say "Paused" over sound."""
        card, names = self._mixer_controls()
        if not names:
            print("# mixer: no control on card %s" % card, file=sys.stderr, flush=True)
            return False
        for n in names:
            for alt in (False, True):
                argv = mixer_args(card, n, mute, alt)
                try:
                    r = subprocess.run(argv, capture_output=True, text=True, timeout=3)
                except Exception as e:
                    print("# mixer: %s: %s" % (n, e), file=sys.stderr, flush=True)
                    break
                if r.returncode:
                    print("# mixer: %s rc=%d %s" % (" ".join(argv[4:]), r.returncode,
                          (r.stderr or "").strip()[:120]), file=sys.stderr, flush=True)
                    continue
                try:
                    o = subprocess.run(["amixer", "-c", card, "sget", n],
                                       capture_output=True, text=True, timeout=2).stdout
                except Exception:
                    return True                      # cannot verify: trust amixer
                state = mixer_state(o)
                if state is None or state == bool(mute):
                    return True
                print("# mixer: %s %s -> read back %s" % (n, argv[5],
                      "muted" if state else "unmuted"), file=sys.stderr, flush=True)
        return False

    def force_unmute(self):
        """Unconditional DAC unmute.  A mute survives a crash or a restart: the
        state lives in the sound card, not in this process (ap_muted starts
        False here), so nothing else would ever clear it."""
        self.ap_muted = False
        if getattr(self, "airplay", None) is not None:
            self.airplay.local_paused = False
        ok = self._mixer(False)
        print("# mixer: unmute %s" % ("ok" if ok else "FAILED"),
              file=sys.stderr, flush=True)
        return ok

    def unmute(self):
        """Drop a local AirPlay mute.  Keeps the flag if the unmute did not take,
        so tick() can retry."""
        if getattr(self, "ap_muted", False):
            if not self._mixer(False):
                return False
            self.ap_muted = False
            if getattr(self, "airplay", None) is not None:
                self.airplay.local_paused = False
        return True

    def airplay_press(self, now):
        """Press in AirPlay. A music app pauses on DACP and shairport reports it;
        a live-stream app ignores the command, so if the phone hasn't reported
        paused AP_PROBE later we silence the DAC instead (see tick())."""
        if getattr(self, "ap_muted", False):
            self.unmute()                    # second press: back to live
            return
        was_paused = bool(getattr(self.airplay, "paused", False))
        self.airplay_remote("PlayPause")
        if not was_paused:                   # resuming: nothing to probe for
            self._ap_probe = now

    def _resume_somafm(self):
        st = next((x for x in self.stations if x["id"] == self.current), None)
        if st:
            self.player.play(st)

    def _build_rows_base(self):
        r = [dict(key="view", label="Stations", kind="choice", options=list(VIEWS))]
        if self.view == "genre":
            r.append(dict(key="genre", label="Genre", kind="choice", options=self.genres() or ["-"]))
        r += [dict(key="sort", label="Sort", kind="choice", options=list(SORTS)),
              dict(key="fav", label="Star this station", kind="toggle"),
              dict(key="source", label="Source", kind="choice", options=["somafm", "airplay"]),
              dict(key="standby", label="Standby", kind="action")]
        self.rows = r
        self.row = min(self.row, len(r) - 1)

    def _value_base(self, key):
        if key == "fav":
            return "\u2605" if self.current in self.favs else "\u2606"
        v = {"view": self.view, "genre": self.genre, "sort": self.sort,
             "source": self.source}.get(key)
        return LABEL.get(v, str(v))

    def _step_value_base(self, key, step):
        row = next(r for r in self.rows if r["key"] == key)
        if row["kind"] != "choice":
            return
        opts = row["options"]
        cur = {"view": self.view, "genre": self.genre, "sort": self.sort,
               "source": self.source}.get(key)
        val = opts[(opts.index(cur) + step) % len(opts)] if cur in opts else opts[0]
        setattr(self, key, val)
        if key in ("view", "sort", "genre"):          # persist: these are settings
            cfg.set(f"ui.{key}", val or "")
        if key == "view":
            if val == "genre" and not self.genre:
                g = self.genres()
                self.genre = g[0] if g else None
                cfg.set("ui.genre", self.genre or "")
            if val == "favorites":
                self.sort = "starred"; cfg.set("ui.sort", "starred")
            elif self.sort == "starred":
                self.sort = "popularity"; cfg.set("ui.sort", "popularity")
            self.build_rows()
        self.refresh()

    def close_menu(self, now):
        origin, self.menu_from = self.menu_from, None
        if origin == "airplay" and self.source == "airplay":                  # menu was opened over the AirPlay screen
            self.mode = "airplay"                # go back to it; never restart SomaFM
            return
        st = self.candidate()
        if st and st["id"] != self.current:
            self.mode, self.deadline = "scrubbing", now + dwell()
        else:
            self.mode = "playing"

    # --- events
    def handle(self, ev, now):
        self.last_input = now
        m = self.mode
        if m == "standby":
            if ev in (PRESS, HOLD):
                self.wake(now)
                if ev == HOLD:
                    self.open_menu(now)
            return

        if m == "playing":
            if ev in (CW, CCW):
                was = self.paused
                self.paused, self.paused_at, self.dimmed = False, 0.0, False
                if was:
                    self._resume_somafm()
                self._scrub(1 if ev == CW else -1, now)
            elif ev == PRESS:
                self.toggle_pause(now)
            elif ev == HOLD:
                self.open_menu(now)
            return

        if m == "scrubbing":
            if ev in (CW, CCW):  self._scrub(1 if ev == CW else -1, now)
            elif ev == PRESS:    self.commit(now)
            elif ev == HOLD:                                  # cancel the scrub
                ids = [s["id"] for s in self.list]
                self.idx = ids.index(self.current) if self.current in ids else 0
                self.mode = "playing"
            return

        if m == "menu_list":
            n = len(self.rows) or 1
            if ev == CW:    self.row = (self.row + 1) % n; self.deadline = now + menu_idle()
            elif ev == CCW: self.row = (self.row - 1) % n; self.deadline = now + menu_idle()
            elif ev == PRESS and self.rows:
                row = self.rows[self.row]
                if row.get("key") == "back":
                    self.close_menu(now)
                elif row.get("kind") == "choice":
                    self.open_sub(row["key"], now)
                elif row.get("key") == "fav":
                    self.toggle_fav(); self.build_rows()
                elif row.get("key") == "standby":
                    self.standby()
            elif ev == HOLD:
                self.close_menu(now)
            return

        if m == "menu_sub":
            sub = self.sub
            if not sub:
                self.mode, self.deadline = "menu_list", now + menu_idle()
                return
            n = len(sub["opts"])
            if ev in (CW, CCW) and n:
                sub["idx"] = (sub["idx"] + (1 if ev == CW else -1)) % n
                self.deadline = now + menu_idle()
            elif ev == PRESS:
                self.apply_opt(now)
            elif ev == HOLD:
                self.sub = None
                self.mode, self.deadline = "menu_list", now + menu_idle()
            return

        if m == "menu_edit":
            row = self.rows[self.row]
            if ev in (CW, CCW):
                self.step_value(row["key"], 1 if ev == CW else -1)
                self.deadline = now + menu_idle()
            elif ev == PRESS:
                self.mode, self.deadline = "menu_list", now + menu_idle()
            elif ev == HOLD:                                  # discard
                if self.backup is not None and row["key"] in ("view", "genre", "sort", "source"):
                    if row["key"] == "source":
                        self.set_source(self.backup or "somafm")
                    else:
                        setattr(self, row["key"], self.backup)
                    if row["key"] in ("view", "genre", "sort"):
                        cfg.set(f"ui.{row['key']}", self.backup or "")
                    if row["key"] == "view":
                        self.build_rows()
                    self.refresh()
                self.mode, self.deadline = "menu_list", now + menu_idle()

    def pause_age(self, now):
        """Seconds the current pause has lasted, or None if nothing is paused."""
        if self.mode == "airplay":
            if getattr(self.airplay, "paused", False):
                return max(0.0, now - self.ap_paused_at) if self.ap_paused_at else 0.0
            return None
        if self.mode == "playing" and self.paused and self.paused_at:
            return now - self.paused_at
        return None

    def tick(self, now):
        # 30 s of silence in any selector/menu -> back to Now Playing.  A
        # timeout is a cancel: it never commits.  Only PRESS switches station.
        if self.mode in ("scrubbing", "menu_sub", "menu_list", "menu_edit"):
            if not self.last_input:             # entered without a knob event
                self.last_input = now
                return False
            if now - self.last_input >= IDLE_BACK:
                self.sub, self.menu_from, self.deadline = None, None, 0.0
                ids = [x["id"] for x in self.list]
                if self.current in ids:
                    self.idx = ids.index(self.current)
                self.mode = "airplay" if self.source == "airplay" else "playing"
                return True
        if self.mode == "airplay":              # phone paused: same 60 s / 30 s ladder
            np_paused = bool(getattr(self.airplay, "paused", False))
            if self._ap_probe and now - self._ap_probe >= AP_PROBE:
                self._ap_probe = 0.0
                if not np_paused and not self.ap_muted:   # the app ignored PlayPause
                    if self._mixer(True):                 # only claim Paused if it stuck
                        self.ap_muted = True
                        self.airplay.local_paused = True
                        self._mute_epoch = getattr(self.airplay, "epoch", 0)
                    return True
            if self.ap_muted and (np_paused or not self.airplay.live
                                  or getattr(self.airplay, "epoch", 0) != getattr(self, "_mute_epoch", -1)):
                if now - getattr(self, "_mix_try", 0.0) >= 0.5:   # retry 2x/s, not 50x
                    self._mix_try = now
                    return self.unmute()
                return False
            if np_paused:
                if not self.ap_paused_at:
                    self.ap_paused_at = now
                    return True
                dt = now - self.ap_paused_at
                if dt >= PAUSE_DIM + PAUSE_SLEEP:
                    self.standby()
                    return True
                if dt >= PAUSE_DIM and not self.dimmed:
                    self.dimmed = True
                    return True
            elif self.ap_paused_at or self.dimmed:
                self.ap_paused_at, self.dimmed = 0.0, False
                return True
        elif self.mode == "playing" and self.paused and self.paused_at:
            dt = now - self.paused_at
            if dt >= PAUSE_DIM + PAUSE_SLEEP:
                self.standby()
                return True
            if dt >= PAUSE_DIM and not self.dimmed:
                self.dimmed = True
                return True
        return False


# ── rendering: always exactly 480x320 ───────────────────────────────────
@lru_cache(maxsize=None)
def font(size, bold=True):
    p = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
         else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if os.path.exists(p):
        return ImageFont.truetype(p, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def wrap(text, fnt, maxw, maxlines=2):
    out, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if fnt.getlength(t) <= maxw:
            cur = t
        else:
            if cur:
                out.append(cur)
            cur = w
            if len(out) == maxlines:
                break
    if cur and len(out) < maxlines:
        out.append(cur)
    return out or [""]


def draw_nowplaying(d, app, now, img=None):
    """SomaFM now-playing card - the same NP.draw_card layout as AirPlay:
    artwork left with the station name underneath, title/artist right,
    status + listener count bottom-left, SOMA badge bottom-right."""
    st = app.candidate()
    if not st or img is None:
        return
    cache = getattr(app, "art", None)
    art = cache.get(st["id"]) if cache is not None else None
    artist, track = split_track(st.get("listening") or "")
    paused = bool(getattr(app, "paused", False))
    NP.draw_card(img, "SomaFM Live", art,
                 title=track or "\u2014", artist=artist or "", album="",
                 sub=st["title"],
                 status="Paused" if paused else "Playing",
                 live=not paused,
                 listeners=st["listeners"],
                 prev_title=getattr(app, "prev_track", ""),
                 prev_artist=getattr(app, "prev_artist", ""))


SCRUB_ROW, SCRUB_HDR, SCRUB_FTR = 60, 38, 42   # station selector geometry


def _fit_title(text, fnt, maxw):
    """Shorten with an ellipsis so a long station name stays on one line."""
    if fnt.getlength(text) <= maxw:
        return text
    while text and fnt.getlength(text.rstrip() + "\u2026") > maxw:
        text = text[:-1]
    return text.rstrip() + "\u2026"


def draw_scrubber(d, app, now, img=None):
    """Station selector shown while turning (mode 'scrubbing').

    Compact rows - small logo, channel name, listener count - with the active
    view and sort in the header so the ordering is visible. Same dwell, press
    to select, hold to cancel.
    """
    if not app.list:
        d.text((W // 2, H // 2), "No stations", font=font(20), fill=DIM, anchor="mm")
        return
    n, idx = len(app.list), max(0, min(app.idx, len(app.list) - 1))

    # header: active view on the left, sort and position on the right
    view = LABEL.get(app.view, app.view)
    if app.view == "genre" and app.genre:
        view = "Genre \u00b7 " + app.genre
    vf = font(16)
    d.text((16, 12), view.upper(), font=vf, fill=ACCENT)
    sort = LABEL.get(app.sort, app.sort)
    if not (app.view == "favorites" and sort == "Starred"):
        d.text((16 + vf.getlength(view.upper()) + 10, 14), "\u00b7 " + sort,
               font=font(14, False), fill=DIM)
    d.text((W - 16, 14), "%d / %d" % (idx + 1, n),
           font=font(14, False), fill=DIM, anchor="ra")

    vis = max(3, min(8, (H - SCRUB_HDR - SCRUB_FTR) // SCRUB_ROW))
    top = max(0, min(idx - vis // 2, n - vis)) if n > vis else 0
    cache = getattr(app, "art", None)
    for row, i in enumerate(range(top, min(n, top + vis))):
        st = app.list[i]
        y = SCRUB_HDR + row * SCRUB_ROW
        sel = (i == idx)
        if sel:
            d.rounded_rectangle((10, y - 2, W - 10, y + 51), 10, fill=(36, 36, 46))

        tx, ty, size = 18, y + 2, 44
        art = cache.thumb(st["id"], size) if cache is not None else None
        if art is not None and img is not None:
            img.paste(art, (tx, ty), _round_mask(size, 10))
        else:
            d.rounded_rectangle((tx, ty, tx + size, ty + size), 10,
                                fill=TILES[zlib.crc32(st["id"].encode()) % len(TILES)])
            d.text((tx + size // 2, ty + size // 2),
                   "".join(w[0] for w in st["title"].split()[:2]).upper(),
                   font=font(16), fill=(255, 255, 255), anchor="mm")

        tfont = font(20 if sel else 19)
        d.text((74, y + 4), _fit_title(st["title"], tfont, W - 74 - 54),
               font=tfont, fill=ACCENT if sel else FG)
        d.text((74, y + 30), f"{st['listeners']:,} listening",
               font=font(13, False), fill=DIM)
        if st["id"] in app.favs:
            d.text((W - 26, y + 24), "\u2605", font=font(18), fill=ACCENT, anchor="mm")

    if n > vis:                          # scrollbar: where we are in the whole list
        zone = vis * SCRUB_ROW
        th = max(18, zone * vis // n)
        ty = SCRUB_HDR + (zone - th) * top // max(1, n - vis)
        d.rounded_rectangle((W - 8, SCRUB_HDR, W - 4, SCRUB_HDR + zone), 2, fill=(34, 34, 42))
        d.rounded_rectangle((W - 8, ty, W - 4, ty + th), 2, fill=(96, 98, 114))

    cur = next((s for s in app.list if s["id"] == app.current), None)
    still = cur["title"] if cur else "\u2014"
    d.text((16, H - SCRUB_FTR + 6),
           _fit_title("still playing \u00b7 " + still, font(14, False), W - 70),
           font=font(14, False), fill=DIM)


def draw_menu(d, app, now):
    d.text((20, 20), "MENU", font=font(22), fill=DIM)
    hint = "turn = move \u00b7 press = select \u00b7 hold = back" if app.mode == "menu_list" else "turn = change \u00b7 press = ok \u00b7 hold = cancel"
    d.text((W - 20, 28), hint, font=font(14, False), fill=DIM, anchor="rm")

    y = 60
    for i, row in enumerate(app.rows):
        sel = (i == app.row)
        if sel:
            d.rounded_rectangle((12, y - 6, W - 12, y + 30), 10, fill=(36, 36, 46))
        col = ACCENT if sel else FG
        d.text((30, y), row["label"], font=font(24, sel), fill=col)
        if row["kind"] == "choice":
            v = app.value(row["key"])
            edit = "\u27e8 " if (sel and app.mode == "menu_edit") else ""
            d.text((W - 30, y + 2), edit + v, font=font(22, sel), fill=col, anchor="ra")
        elif row["kind"] == "toggle":
            d.text((W - 30, y), app.value(row["key"]), font=font(24), fill=col, anchor="ra")
        y += 38

    if app.source == "airplay":
        who = getattr(getattr(app, "airplay", None), "sender", "")
        label = "source: airplay" + (f" \u00b7 {who}" if who else "")
    else:
        cur = next((s for s in app.list if s["id"] == app.current), None)
        label = "playing: " + (cur["title"] if cur else "\u2014")
    d.text((20, 290), label, font=font(15, False), fill=DIM)

def draw_submenu(d, app, now):
    sub = app.sub or {"key": "", "opts": [], "idx": 0}
    n = len(sub["opts"])
    label = next((r.get("label", "") for r in app.rows if r.get("key") == sub["key"]), sub["key"])
    d.text((20, 20), label.upper(), font=font(22), fill=DIM)
    d.text((W - 20, 28), "turn = move \u00b7 press = ok \u00b7 hold = back",
           font=font(14, False), fill=DIM, anchor="rm")
    span = 5
    top = max(0, min(sub["idx"] - span // 2, max(0, n - span)))
    y = 62
    for i in range(top, min(n, top + span)):
        sel = (i == sub["idx"])
        if sel:
            d.rounded_rectangle((12, y - 6, W - 12, y + 30), 10, fill=(36, 36, 46))
        col = ACCENT if sel else FG
        d.text((30, y), sub["opts"][i], font=font(24, sel), fill=col)
        if i == 0:
            d.text((W - 30, y + 4), "current", font=font(14, False), fill=DIM, anchor="ra")
        y += 38
    if n > span:
        d.text((W - 20, 290), "%d/%d" % (sub["idx"] + 1, n),
               font=font(14, False), fill=DIM, anchor="ra")


def render(app, now):
    if app.mode == "airplay":                       # AirPlay owns the screen
        img = NP.render_airplay(app.airplay)
    else:
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        if app.mode == "standby":
            d.rounded_rectangle((W // 2 - 60, H // 2 - 3, W // 2 + 60, H // 2 + 3), 3, fill=(40, 40, 50))
        elif app.mode in ("menu_list", "menu_edit"):
            draw_menu(d, app, now)
        elif app.mode == "menu_sub":
            draw_submenu(d, app, now)
        elif app.mode == "scrubbing":
            draw_scrubber(d, app, now, img)
        else:
            draw_nowplaying(d, app, now, img)

    age = app.pause_age(now)
    if getattr(app, "dimmed", False):
        img = Image.blend(img, Image.new("RGB", img.size, (0, 0, 0)), DIM_BLEND)
        if age is not None:                         # standby countdown: darker, and always on top
            img = Image.blend(img, Image.new("RGB", img.size, (0, 0, 0)), COUNTDOWN_BLEND)
            d = ImageDraw.Draw(img)
            txt, f = "standby in %ds" % max(0, int(PAUSE_DIM + PAUSE_SLEEP - age)), font(15)
            bw = d.textlength(txt, font=f) + 24
            x0 = W - 14 - bw
            d.rounded_rectangle((x0, 12, W - 14, 40), 8, fill=(18, 18, 24))
            d.text(((x0 + W - 14) / 2, 26), txt, font=f, fill=ACCENT, anchor="mm")
    return img

# ── presenters ──────────────────────────────────────────────────────────
class SnapshotPresenter:
    def __init__(self, outdir):
        os.makedirs(outdir, exist_ok=True)
        self.dir, self.n, self.tag, self.t = outdir, 0, None, 0.0

    def present(self, img, tag, now=0.0):
        if tag == self.tag and now - self.t < 0.4:
            return
        self.n += 1
        self.tag, self.t = tag, now
        img.save(os.path.join(self.dir, f"{self.n:03d}-{tag}.png"))
        print(f"# frame {self.n:03d} {tag}", flush=True)


class HdmiPresenter:
    def __init__(self, scale=3, driver=os.environ.get("SDL_VIDEODRIVER", "kmsdrm")):
        os.environ["SDL_VIDEODRIVER"] = driver
        import pygame
        self.pg = pygame
        pygame.display.init()
        self.screen = pygame.display.set_mode((W * scale, H * scale))

    def present(self, img, tag, now=0.0):
        pg = self.pg
        s = pg.image.frombytes(img.tobytes(), (W, H), "RGB")
        s = s.convert(self.screen)   # match display format: kmsdrm is 32-bit, PIL surface is 24-bit
        pg.transform.scale(s, self.screen.get_size(), self.screen)
        pg.display.flip()


# ── input sources ───────────────────────────────────────────────────────
class EvdevDial:
    """Rotary encoder stand-in on an evdev device: numpad, keyboard, or the real thing.

    Every key argument takes comma-separated aliases, so KEY_KPENTER,KEY_ENTER
    works whichever one the numpad reports.

    Hold semantics: holding a press key for ui.long_press_ms emits HOLD instead
    of PRESS (kernel autorepeat, value 2, is ignored). A key listed in `hold`
    emits HOLD on its down edge — a shortcut for keys you can't hold.
    """
    def __init__(self, path, cw="KEY_VOLUMEUP", ccw="KEY_VOLUMEDOWN",
                 press="KEY_MUTE", hold="", grab=False, quit=""):
        import evdev
        self.ec = evdev.ecodes
        self.dev = evdev.InputDevice(path)
        self._grab = grab
        if grab:
            self.dev.grab()          # EVIOCGRAB: the console stops seeing this device
        names = lambda v: {getattr(self.ec, n.strip())
                           for n in str(v or "").split(",") if n.strip()}
        self.k_cw, self.k_ccw = names(cw), names(ccw)
        self.k_press, self.k_hold = names(press), names(hold)
        self.k_quit, self.quit = names(quit), False
        self._down, self._fired = None, False

    def close(self):
        if self._grab:
            try:
                self.dev.ungrab()
            except OSError:
                pass

    def poll(self, timeout):
        out = []
        if self._down is not None and not self._fired and time.monotonic() - self._down > long_press():
            self._fired = True
            out.append(HOLD)
        if select.select([self.dev.fd], [], [], timeout)[0]:
            for e in self.dev.read():
                if e.type == self.ec.EV_KEY:
                    if e.value == 2:                 # kernel autorepeat
                        continue
                    if e.value == 1:                 # down
                        if e.code in self.k_cw:      out.append(CW)
                        elif e.code in self.k_ccw:   out.append(CCW)
                        elif e.code in self.k_press:
                            self._down, self._fired = time.monotonic(), False
                        elif e.code in self.k_hold:
                            out.append(HOLD)
                        elif e.code in self.k_quit:
                            self.quit = True
                    elif e.code in self.k_press and self._down is not None:   # up
                        if not self._fired:
                            out.append(PRESS)
                        self._down = None
                elif e.type == self.ec.EV_REL and e.code == self.ec.REL_WHEEL:
                    out.append(CW if e.value > 0 else CCW)
        return out


class StdinDial:
    MAP = {"r": CW, "l": CCW, ".": PRESS, "_": HOLD}

    def __init__(self):
        import termios, tty
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)

    def close(self):
        import termios
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def poll(self, timeout):
        if not select.select([self.fd], [], [], timeout)[0]:
            return []
        ch = os.read(self.fd, 1).decode(errors="ignore")
        return [self.MAP[ch]] if ch in self.MAP else []


class ScriptDial:
    def __init__(self, script):
        self.script, self.t0 = list(script), time.monotonic()

    def poll(self, timeout):
        time.sleep(min(timeout, 0.05))
        now = time.monotonic() - self.t0
        out = [ev for t, ev in self.script if t <= now]
        self.script = [(t, ev) for t, ev in self.script if t > now]
        return out


DEMO = [(0.5, CW), (1.6, CW), (2.6, PRESS), (3.4, CW), (4.2, PRESS), (5.2, CW),
        (6.0, PRESS), (6.8, CW), (7.8, HOLD), (8.4, HOLD), (9.2, HOLD)]


def capture(path):
    import evdev
    dev = evdev.InputDevice(path)
    print(f"# {dev.name} — turn/press the dial, Ctrl-C to stop", flush=True)
    for e in dev.read_loop():
        if e.type in (evdev.ecodes.EV_KEY, evdev.ecodes.EV_REL):
            name = evdev.ecodes.bytype[e.type].get(e.code, e.code)
            print(f"{evdev.ecodes.EV[e.type]:<8} {name!s:<18} value={e.value}", flush=True)


def _escape(src, presenter):
    """True when the app should exit.

    src.quit   - evdev quit key (KEY_KPASTERISK) or terminal 'q'
    SDL_QUIT   - SDL's SIGINT/SIGTERM handler turns the signal into an event
    KEYDOWN    - on a local tty SDL mutes the console keyboard, so Ctrl-C never
                 becomes a signal; it arrives as a plain key event instead
    """
    if getattr(src, "quit", False):
        return True
    if type(src).__name__ == "SdlKeyDial":      # it drains pygame's queue itself
        return False
    pg = getattr(presenter, "pg", None)
    if pg is None:
        return False
    pg.event.pump()
    for e in pg.event.get():
        if e.type == pg.QUIT:
            return True
        if e.type == pg.KEYDOWN:
            if e.key in (pg.K_q, pg.K_ESCAPE):
                return True
            if e.key in (pg.K_c, pg.K_d) and e.mod & pg.KMOD_CTRL:
                return True
    return False


_HB = [0.0]                       # last watchdog heartbeat write (monotonic s)


def main():
    os.environ.setdefault("SDL_NO_SIGNAL_HANDLERS", "1")   # otherwise SDL2 eats Ctrl-C into an unread SDL_QUIT
    import signal
    signal.signal(signal.SIGINT, signal.default_int_handler)
    def _sigterm(_s, _f):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _sigterm)
    import faulthandler
    faulthandler.register(signal.SIGUSR1, all_threads=True)   # kill -USR1 -> stacks
    global cfg
    p = argparse.ArgumentParser()
    p.add_argument("--live", action="store_true")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--evdev")
    p.add_argument("--grab", action="store_true", help="EVIOCGRAB the device so the console stops receiving it")
    p.add_argument("--capture")
    p.add_argument("--key-cw", default="KEY_VOLUMEUP")
    p.add_argument("--key-ccw", default="KEY_VOLUMEDOWN")
    p.add_argument("--key-press", default="KEY_MUTE")
    p.add_argument("--key-hold", default="", help="comma-separated keys that fire hold immediately (e.g. KEY_KPDOT)")
    p.add_argument("--key-quit", default="", help="comma-separated keys that quit (e.g. KEY_KPASTERISK)")
    p.add_argument("--snapshot", metavar="DIR")
    p.add_argument("--scale", type=int, default=3)
    p.add_argument("--audio", action="store_true")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--settings", metavar="FILE",
                   help="alternate settings file (default: $SOMABOX_SETTINGS or /etc/somabox/settings.json)")
    a = p.parse_args()

    if a.capture:
        return capture(a.capture)

    if a.settings:
        os.environ["SOMABOX_SETTINGS"] = os.path.abspath(a.settings)
    cfg = C.Config()
    cfg.watch()                       # picks up edits made by the web page / another process
    print(f"# settings {cfg.path}\n"
          f"# dwell={cfg.get('ui.dwell_ms')}ms hold={cfg.get('ui.long_press_ms')}ms "
          f"menu_idle={cfg.get('ui.menu_idle_s')}s view={cfg.get('ui.view')} "
          f"sort={cfg.get('ui.sort')} dac={cfg.get('audio.dac_card')}", flush=True)

    app = App(load_stations(a.live), Player(a.audio))
    app.airplay = NP.NowPlaying()          # shairport-sync metadata pipe
    app.art = ArtCache(app.stations)        # station logos, background fetch
    # start paused: nothing is playing until the knob is pressed
    if app.mode == "playing" and getattr(app.player, "proc", None) is None:
        app.paused, app.paused_at, app.dimmed = True, time.monotonic(), False
    poller = TrackPoller(app)
    poller.start()
    presenter = SnapshotPresenter(a.snapshot) if a.snapshot else HdmiPresenter(a.scale)

    if a.evdev:
        src = EvdevDial(a.evdev, a.key_cw, a.key_ccw, a.key_press, a.key_hold, grab=a.grab, quit=a.key_quit)
    elif a.stdin:
        src = StdinDial()
        print("# dial: r=next l=prev .=press _=hold  (Ctrl-C to quit)", flush=True)
    else:
        src = ScriptDial(DEMO)

    app.force_unmute()                # clear any mute left in the card
    dirty, last_state = True, None
    live_prev = None
    try:
        while not _escape(src, presenter):
            try:
                for tag in app.airplay.poll(0):          # metadata pipe -> state
                    dirty = True
                    if (tag in ("start", "conn") and app.mode != "airplay"
                            and time.monotonic() >= app.suppress_until):
                        if app.mode in ("playing", "scrubbing"):
                            app.player.stop()            # AirPlay takes over
                        app.source = "airplay"
                        app.mode = "airplay"
                now = time.monotonic()
                for ev in src.poll(0.05):
                    dirty = True
                    app.last_input = now                 # any knob event, any mode
                    if app.mode == "airplay":            # spin = next/prev, press = play/pause, hold = menu
                        if ev == PRESS:   app.airplay_press(now)
                        elif ev == CW:    app.airplay_remote("Next")
                        elif ev == CCW:   app.airplay_remote("Previous")
                        elif ev == HOLD:
                            app.open_menu(now, "airplay")
                        continue
                    app.handle(ev, now)
                now = time.monotonic()
                if app.tick(now):
                    dirty = True
                if app.dimmed:              # countdown ticks: force one redraw per second
                    sec = int(now)
                    if sec != app._cd_sec:
                        app._cd_sec = sec
                        dirty = True
                live = bool(getattr(app.airplay, "live", False))
                if live != live_prev:
                    live_prev, dirty = live, True        # Playing <-> idle flips
                got = poller.take()
                if got and got[0] == app.current:
                    st = next((x for x in app.stations if x["id"] == app.current), None)
                    if st and st.get("listening") != got[1]:
                        app.note_track(st.get("listening") or "")
                        st["listening"] = got[1]
                        dirty = True
                if dirty or app.mode in ("scrubbing", "menu_list", "menu_edit", "menu_sub"):
                    presenter.present(render(app, now), app.mode, now)
                    dirty = False
                if app.art.take():
                    dirty = True
                if getattr(app, "listener_dirty", False):
                    app.listener_dirty, dirty = False, True
                sig = (app.mode, app.current, app.view, app.sort)
                if sig != last_state:
                    publish_state(app)
                    last_state = sig
            except Exception:                # log + keep draining; never die mid-session
                import traceback
                traceback.print_exc()
                dirty = True
                time.sleep(0.2)
            if now - _HB[0] > 1.0:                 # watchdog heartbeat (tmpfs, no SD wear)
                _HB[0] = now
                try:
                    os.makedirs("/run/somabox", exist_ok=True)
                    with open("/run/somabox/heartbeat", "w") as f:
                        f.write("%.0f\n" % time.clock_gettime(time.CLOCK_BOOTTIME))
                except Exception:
                    pass

            time.sleep(0.02)
    except KeyboardInterrupt:
        pass
    finally:
        if isinstance(src, StdinDial):
            src.close()
        app.unmute()                     # don't leave the DAC muted for the next start
        app.player.stop()
        app.airplay.close()


if __name__ == "__main__":
    main()
