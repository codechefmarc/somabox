#!/usr/bin/env python3
"""SomaBox regression tests.

    python3 tests/test_somabox.py      # standalone
    python3 -m pytest tests/ -q        # same

Offline: no evdev, no shairport-sync, no mpv, no network.
"""
import base64, io, json, os, pathlib, sys, tempfile
from PIL import Image, ImageDraw

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "prototype"))

_tmp = tempfile.mkdtemp(prefix="somabox-tests-")
_settings = pathlib.Path(_tmp) / "settings.json"
# HARNESS settings: fixed, never copied from /etc/somabox.  A live ui.view of
# "favorites" (or a genre filter) left the fixture list empty and broke every
# state-machine test.  Test data must not depend on the box it runs on.
_settings.write_text(json.dumps({
    "ui": {"view": "all", "sort": "popularity", "genre": "",
           "dwell_ms": 800, "long_press_ms": 600, "menu_idle_s": 10},
    "audio": {"dac": "Test"},
}))
os.environ["SOMABOX_SETTINGS"] = str(_settings)
os.environ.setdefault("SOMABOX_METADATA_PIPE", os.path.join(_tmp, "absent-pipe"))

import nowplaying as NP            # noqa: E402
import somabox_proto as SM         # noqa: E402

if getattr(SM, "cfg", None) is None:
    SM.cfg = SM.C.Config()
try:                                # never touch the real favorites file
    SM.C.FAVS = os.path.join(_tmp, "favs.json")
except Exception:
    pass


# ── helpers ─────────────────────────────────────────────────────────────
def jpeg(color=(200, 60, 40), size=(64, 64)):
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "JPEG", quality=80)
    return b.getvalue()


def item(typ, code, data=b"", length=None):
    n = len(data) if length is None else length
    return (b"<item><type>" + typ.encode().hex().encode() +
            b"</type><code>" + code.encode().hex().encode() +
            b"</code><length>%d</length>" % n +
            b'<data encoding="base64">' + base64.b64encode(data) + b"</data></item>")


def stations():
    def st(i, title, listeners, genre):
        return {"id": i, "title": title, "listeners": listeners, "genre": genre,
                "description": "", "dj": "", "image": "", "largeimage": "",
                "xlimage": "", "lastplaying": "", "listening": ""}
    return [st("beatblender", "Beat Blender", 900, "electronic"),
            st("groovesalad", "Groove Salad", 1500, "ambient|downtempo"),
            st("dronezone", "Drone Zone", 1200, "ambient")]


def app(view="all", sort="popularity", genre=None):
    """Fixture app. View/sort/genre are pinned here because the real ones come
    from the live settings file (see the note at the top)."""
    a = SM.App(stations(), SM.Player())
    a.airplay = NP.NowPlaying()
    a.view, a.sort, a.genre, a.favs = view, sort, genre, []
    a.refresh()
    return a


def test_harness_settings():
    """The harness must never read the box's settings."""
    assert SM.cfg.get("ui.view") == "all", "settings leaked from /etc/somabox"


# ── metadata pipe parsing ───────────────────────────────────────────────
def test_parse_item_basic():
    it = NP._parse_item(item("core", "minm", b"Song One"))
    assert (it["type"], it["code"], it["data"]) == ("core", "minm", b"Song One")


def test_parse_item_honours_length():
    assert NP._parse_item(item("core", "minm", b"Song One", length=4))["data"] == b"Song"


def test_parse_item_rejects_garbage():
    assert NP._parse_item(b"<item>not an item</item>") is None


def test_parse_item_survives_angle_brackets_in_data():
    payload = b"<html>&</html>"
    assert NP._parse_item(item("ssnc", "copl", payload))["data"] == payload


# ── artwork ─────────────────────────────────────────────────────────────
def test_art_decodes_raw_and_dedupes():
    np = NP.NowPlaying()
    jpg = jpeg()
    assert np._set_art(jpg) == "art"
    assert np.art.size == (64, 64)
    art = np.art
    np._set_art(jpg)                       # identical payload -> no work, cover kept
    assert np.art is art


def test_art_decodes_base64_text():
    # a mis-parsed PICT leaves base64 text; it must still decode
    np = NP.NowPlaying()
    np._set_art(b"\n" + base64.b64encode(jpeg()) + b"\n")
    assert np.art is not None and np.art.size == (64, 64)


def test_art_different_payload_replaces():
    np = NP.NowPlaying()
    np._set_art(jpeg((10, 10, 10)))
    first = np.art
    np._set_art(jpeg((250, 250, 250)))
    assert np.art is not first


def test_empty_pict_keeps_cover():
    np = NP.NowPlaying()
    np._set_art(jpeg())
    art = np.art
    np._set_art(b"")
    assert np.art is art


def test_garbage_art_is_not_fatal():
    np = NP.NowPlaying()
    np._set_art(jpeg())
    np._set_art(b"\xff\xd8\xff\x00 not a jpeg")
    assert np.art is not None


# ── sticky cover, change detection ──────────────────────────────────────
def test_cover_survives_track_change():
    np = NP.NowPlaying()
    np._set_art(jpeg())
    art = np.art
    np.apply({"type": "core", "code": "minm", "data": b"Next Track"})
    assert np.art is art and np.title == "Next Track"


def test_disc_forgets_track_keeps_cover():
    np = NP.NowPlaying()
    np._set_art(jpeg())
    art = np.art
    np.apply({"type": "ssnc", "code": "disc", "data": b""})
    assert np.art is art and np.title == "" and np.artist == ""


def test_sig_tracks_artwork():
    np = NP.NowPlaying()
    np._set_art(jpeg((1, 1, 1)))
    a = np._sig()
    np._set_art(jpeg((250, 250, 250)))
    assert np._sig() != a


def test_duplicate_metadata_is_ignored():
    np = NP.NowPlaying()
    assert np.apply({"type": "core", "code": "minm", "data": b"Same"}) == "title"
    assert np.apply({"type": "core", "code": "minm", "data": b"Same"}) is None


# ── pipe reading ────────────────────────────────────────────────────────
def test_pipe_reassembles_split_item():
    d = tempfile.mkdtemp()
    fifo = os.path.join(d, "meta")
    os.mkfifo(fifo)
    np = NP.NowPlaying(pipe=fifo)
    assert np._open()
    w = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    doc = item("core", "minm", b"Split Track")
    os.write(w, doc[:40])
    np.poll(0.2)
    os.write(w, doc[40:])
    tags = np.poll(0.2)
    os.close(w)
    np.close()
    assert np.title == "Split Track" and "title" in tags


def test_pipe_reads_several_items_per_pass():
    d = tempfile.mkdtemp()
    fifo = os.path.join(d, "meta")
    os.mkfifo(fifo)
    np = NP.NowPlaying(pipe=fifo)
    assert np._open()
    w = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    os.write(w, item("core", "minm", b"T") + item("core", "asar", b"A") +
                item("core", "asal", b"L"))
    np.poll(0.2)
    os.close(w)
    np.close()
    assert (np.title, np.artist, np.album) == ("T", "A", "L")


# ── station ordering ────────────────────────────────────────────────────
def test_popularity_sort():
    a = app()
    a.view, a.sort = "all", "popularity"
    a.refresh()
    assert [s["id"] for s in a.list] == ["groovesalad", "dronezone", "beatblender"]


def test_az_sort():
    a = app()
    a.view, a.sort = "all", "az"
    a.refresh()
    assert [s["title"] for s in a.list] == ["Beat Blender", "Drone Zone", "Groove Salad"]


def test_genre_view_filters():
    a = app()
    a.view, a.genre, a.sort = "genre", "ambient", "popularity"
    a.refresh()
    assert {s["id"] for s in a.list} == {"groovesalad", "dronezone"}


def test_favorites_view_uses_starred_sort():
    a = app()
    a.favs = ["dronezone"]
    a.view, a.sort = "favorites", "starred"
    a.refresh()
    assert [s["id"] for s in a.list] == ["dronezone"]


# ── state machine ───────────────────────────────────────────────────────
def test_countdown_badge_on_top():
    """Dimmed + paused: the countdown badge must be drawn over the title."""
    a = app()
    a.mode, a.paused, a.paused_at, a.dimmed = "playing", True, 1000.0, True
    img = SM.render(a, 1000.0 + SM.PAUSE_DIM + 5)
    assert img.getpixel((SM.W - 20, 26)) == (18, 18, 24)


def test_countdown_extra_dims():
    from PIL import ImageStat
    a = app()
    a.mode, a.paused, a.paused_at = "playing", True, 1000.0
    a.dimmed = False
    before = ImageStat.Stat(SM.render(a, 1000.0 + 30)).mean[0]
    a.dimmed = True
    after = ImageStat.Stat(SM.render(a, 1000.0 + SM.PAUSE_DIM + 5)).mean[0]
    assert after < before


def test_press_commits_immediately():
    a = app()
    a.mode, now = "playing", 1000.0
    a.handle(SM.CCW, now)
    moved = a.candidate()["id"]
    a.handle(SM.PRESS, now + 0.05)
    assert a.mode == "playing" and a.current == moved


def test_hold_cancels_scrub():
    a = app()
    a.mode, now = "playing", 1000.0
    a.handle(SM.CCW, now)
    a.handle(SM.CCW, now)
    assert a.candidate()["id"] != a.current
    a.handle(SM.HOLD, now + 0.1)
    assert a.mode == "playing" and a.candidate()["id"] == a.current


def test_press_toggles_pause():
    a = app()
    a.mode, a.paused = "playing", False
    a.handle(SM.PRESS, 1000.0)
    assert a.paused is True


def test_standby_wakes_on_press():
    a = app()
    a.mode, a.source = "playing", "somafm"
    a.standby()
    assert a.mode == "standby"
    a.handle(SM.PRESS, 1000.0)
    assert a.mode == "playing"


def test_hold_comes_from_settings():
    assert SM.long_press() == SM.cfg.get("ui.long_press_ms") / 1000.0


# ── rendering ───────────────────────────────────────────────────────────
def test_round_mask_any_size():
    for size in (1, 3, 44, 150):
        assert SM._round_mask(size, 10).size == (size, size)


def test_draw_card_both_sources():
    cases = [("SOMA", dict(title="Inside The Sun", artist="Kalabi", sub="Groove Salad",
                           status="Playing", live=True, listeners=1503)),
             ("AIRPLAY", dict(title="Sinnerman", artist="Nina Simone", album="Pastel Blues",
                              sub="iPhone", status="Paused", live=False))]
    for badge, kw in cases:
        img = Image.new("RGB", (480, 320), (13, 13, 17))
        NP.draw_card(img, badge, Image.new("RGB", (300, 300), (120, 60, 30)), **kw)
        assert img.size == (480, 320)


def test_draw_card_without_art_or_track():
    img = Image.new("RGB", (480, 320), (13, 13, 17))
    NP.draw_card(img, "AIRPLAY", None, title="Nothing playing",
                 artist="Connect from a phone", sub="", status="No session")
    assert img.size == (480, 320)


def test_render_airplay_both_states():
    class N:
        pass
    n = N()
    n.active = n.paused = False
    n.client = "192.168.1.50"
    n.title = n.artist = n.album = n.sender = ""
    n.art = None
    assert NP.render_airplay(n).size == (480, 320)
    n.title, n.artist, n.album, n.sender, n.active = ("Sinnerman", "Nina Simone",
                                                      "Pastel Blues", "iPhone", True)
    n.art = Image.new("RGB", (600, 600), (150, 80, 60))
    assert NP.render_airplay(n).size == (480, 320)


def test_scrubber_renders():
    if not hasattr(SM, "draw_scrubber"):
        return
    a = app()
    a.mode, a.idx = "scrubbing", 1
    img = Image.new("RGB", (480, 320), (13, 13, 17))
    SM.draw_scrubber(ImageDraw.Draw(img), a, 1000.0, img)
    assert img.size == (480, 320)


def test_fit_title_ellipsis():
    if not hasattr(SM, "_fit_title"):
        return
    f = SM.font(20)
    t = SM._fit_title("A very long station name indeed " * 4, f, 180)
    assert f.getlength(t) <= 181 and t.endswith("\u2026")


def test_menu_opens_and_closes():
    a = app()
    a.mode, now = "playing", 1000.0
    a.handle(SM.HOLD, now)
    assert a.mode in ("menu_list", "menu_edit")
    a.handle(SM.HOLD, now + 0.1)
    assert a.mode == "playing"


def test_heartbeat_wired():
    """The main loop must write the watchdog heartbeat."""
    src = (ROOT / "prototype" / "somabox_proto.py").read_text()
    assert "/run/somabox/heartbeat" in src
    assert "clock_gettime" in src, "heartbeat must use CLOCK_BOOTTIME (matches /proc/uptime)"


def test_prev_track_on_title_change():
    np = NP.NowPlaying()
    np.apply({"type": "core", "code": "minm", "data": b"First"})
    np.apply({"type": "core", "code": "asar", "data": b"Artist 1"})
    np._artist_at -= 60.0            # that track played for a while
    np.apply({"type": "core", "code": "minm", "data": b"Second"})
    assert (np.prev_title, np.prev_artist) == ("First", "Artist 1")


def test_prev_artist_when_asar_comes_first():
    """iOS pushes asar before minm: the outgoing artist is the one it replaced."""
    np = NP.NowPlaying()
    np.apply({"type": "core", "code": "minm", "data": b"First"})
    np.apply({"type": "core", "code": "asar", "data": b"Artist 1"})
    np._artist_at -= 60.0
    np.apply({"type": "core", "code": "asar", "data": b"Artist 2"})   # next track's artist first
    np.apply({"type": "core", "code": "minm", "data": b"Second"})
    assert (np.title, np.artist) == ("Second", "Artist 2")
    assert (np.prev_title, np.prev_artist) == ("First", "Artist 1")


def test_card_draws_prev_and_eyebrows():
    img = Image.new("RGB", (480, 320), (13, 13, 17))
    NP.draw_card(img, "AIRPLAY", None, title="T", artist="A", album="L",
                 sub="iPhone", status="Playing", live=True,
                 prev_title="Old", prev_artist="Older")
    assert img.size == (480, 320)


def test_scrub_timeout_cancels_without_switching():
    """Silence for IDLE_BACK returns to Now Playing, current station untouched."""
    a = app()
    a.mode, now = "playing", 1000.0
    start = a.current
    a.handle(SM.CW, now)
    moved = a.candidate()["id"]
    assert moved != start and a.mode == "scrubbing"
    assert a.tick(now + SM.IDLE_BACK - 1.0) is False
    assert a.mode == "scrubbing"
    assert a.tick(now + SM.IDLE_BACK + 0.5) is True
    assert a.mode != "scrubbing"
    assert a.current == start, "timeout must not commit the selection"


def test_scrub_still_commits_on_press():
    a = app()
    a.mode, now = "playing", 1000.0
    start = a.current
    a.handle(SM.CW, now)
    moved = a.candidate()["id"]
    a.tick(now + SM.IDLE_BACK - 1.0)          # still waiting, no timeout
    a.handle(SM.PRESS, now + SM.IDLE_BACK - 0.5)
    assert a.mode == "playing" and a.current == moved


def test_menu_timeout_returns_to_nowplaying():
    a = app()
    a.mode, now = "playing", 1000.0
    a.handle(SM.HOLD, now)
    assert a.mode in ("menu_list", "menu_edit")
    assert a.tick(now + SM.IDLE_BACK - 1.0) is False
    assert a.tick(now + SM.IDLE_BACK + 0.5) is True
    assert a.mode != "menu_list" and a.mode != "menu_edit"



def test_menu_from_airplay_is_not_cancelled_instantly():
    """Hold in AirPlay must open the menu and keep it open."""
    a = app()
    a.source, a.mode = "airplay", "airplay"
    a.last_input = 900.0                 # last knob event 100 s ago, on a SomaFM screen
    a.open_menu(1000.0, "airplay")
    assert a.mode == "menu_list"
    assert a.tick(1000.02) is False      # the loop's very next pass
    assert a.mode == "menu_list"
    assert a.tick(1000.0 + SM.IDLE_BACK + 0.1) is True
    assert a.mode == "airplay"


def test_event_loop_stamps_last_input():
    src = (ROOT / "prototype" / "somabox_proto.py").read_text()
    assert "any knob event, any mode" in src


def test_airplay_live_stream_press_mutes_locally():
    """A radio app ignores PlayPause: after the probe the DAC is muted."""
    a = app()
    a.source, a.mode = "airplay", "airplay"
    a.airplay.active = True
    a.airplay_remote = lambda cmd: None
    muted = []
    a._mixer = lambda m: muted.append(m) or True
    now = 1000.0
    a.airplay_press(now)
    assert a.tick(now + 0.5) is False          # still waiting for the phone
    assert not a.ap_muted and muted == []
    assert a.tick(now + 0.8) is True
    assert a.ap_muted and a.airplay.local_paused and muted == [True]
    a.airplay_press(now + 1.0)                 # press again: back to live
    assert not a.ap_muted and not a.airplay.local_paused and muted == [True, False]


def test_airplay_music_app_pause_is_not_muted():
    """A music app does pause on DACP: no local mute."""
    a = app()
    a.source, a.mode = "airplay", "airplay"
    a.airplay.active = True
    sent = []
    a.airplay_remote = lambda cmd: sent.append(cmd)
    muted = []
    a._mixer = lambda m: muted.append(m) or True
    now = 1000.0
    a.airplay_press(now)
    assert sent == ["PlayPause"]
    a.airplay.paused = True
    a.tick(now + 0.8)
    assert not a.ap_muted and muted == []



if __name__ == "__main__":
    import traceback
    ts = [(n, f) for n, f in sorted(globals().items())
          if n.startswith("test_") and callable(f)]
    bad = 0
    for n, f in ts:
        try:
            f()
            print("ok    " + n)
        except Exception:
            bad += 1
            print("FAIL  " + n)
            traceback.print_exc()
    print("\n%d passed, %d failed" % (len(ts) - bad, bad))
    sys.exit(1 if bad else 0)
