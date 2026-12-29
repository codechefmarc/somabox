#!/usr/bin/env python3
"""somabox/prototype/config.py — one schema, one file, validated, hot-reloadable.

Every setting the box has lives in SCHEMA. Knob UI, player and (later) the web
page all read and write through this module, so a value can never be spelled
two ways or live in two places.

    python3 config.py list
    python3 config.py get ui.dwell_ms
    python3 config.py set ui.dwell_ms 500
    python3 config.py defaults
"""
from __future__ import annotations

import argparse, fcntl, json, os, sys, threading, time

SITE  = "/etc/somabox/settings.json"
RUN   = "/run/somabox"
STATE = "/var/lib/somabox"
CACHE = STATE + "/cache"
FAVS  = STATE + "/favorites.json"

# tier: hot       -> applied while playing
#       restart   -> needs `somabox-apply` (renders templates + restarts units)
#       provision -> hardware/identity, web UI read-only
SCHEMA = {
    "display.brightness":      dict(t="int",    min=5, max=100, unit="%",  default=80,  tier="hot",       section="Display",  label="Brightness"),
    "display.dim_after_s":     dict(t="int",    min=0, max=1800, unit="s", default=60,  tier="hot",       section="Display",  label="Dim after", note="0 = never"),
    "display.standby_after_s": dict(t="int",    min=0, max=7200, unit="s", default=0,   tier="hot",       section="Display",  label="Standby after", note="0 = never"),
    "ui.view":                 dict(t="choice", choices=["all", "favorites", "genre"], default="all", tier="hot", section="Stations", label="Stations shown"),
    "ui.genre":                dict(t="str",    default="",     tier="hot",       section="Stations", label="Genre filter", note="empty = first available"),
    "ui.sort":                 dict(t="choice", choices=["popularity", "az", "genre", "featured", "starred"], default="popularity", tier="hot", section="Stations", label="Sort by"),
    "ui.dwell_ms":             dict(t="int",    min=200, max=2000, unit="ms", default=700, tier="hot", section="Knob", label="Knob commit delay"),
    "ui.long_press_ms":        dict(t="int",    min=300, max=1500, unit="ms", default=600, tier="hot", section="Knob", label="Long-press threshold"),
    "ui.menu_idle_s":          dict(t="int",    min=3,   max=60,   unit="s",  default=10,  tier="hot", section="Knob", label="Menu auto-close"),
    "audio.dac_card":          dict(t="str",    default="Audio", tier="restart", section="Audio",   label="ALSA card id", note="Audio = FiiO E10K; sndrpihifiberry for an I2S HAT"),
    "audio.stream_format":     dict(t="choice", choices=["aac", "aacp", "mp3"], default="aac", tier="restart", section="Audio", label="Preferred format"),
    "airplay.name":            dict(t="str",    default="SomaBox", tier="restart", section="AirPlay", label="AirPlay name"),
    "airplay.idle_return_s":   dict(t="int",    min=0, max=3600, unit="s", default=120, tier="hot", section="AirPlay", label="Return to SomaFM after", note="0 = stay on AirPlay"),
    "system.hostname":         dict(t="str",    default="somabox", tier="provision", section="System", label="Hostname"),
}


def coerce(key, value):
    """Never raise: bad input becomes the documented default."""
    spec = SCHEMA[key]
    t = spec["t"]
    if t == "int":
        try:
            v = int(value)
        except (TypeError, ValueError):
            return spec["default"]
        return max(spec["min"], min(spec["max"], v))
    if t == "choice":
        return value if value in spec["choices"] else spec["default"]
    if t == "bool":
        return bool(value)
    return (str(value) or spec["default"])[:200]


def defaults():
    return {k: s["default"] for k, s in SCHEMA.items()}


class Config:
    """Thread-safe, atomic, watches its own file for edits made elsewhere."""

    def __init__(self, path=None):
        # resolved at call time, so --settings / $SOMABOX_SETTINGS is honoured
        self.path = path or os.environ.get("SOMABOX_SETTINGS") or SITE
        self.lockfile = self.path + ".lock"
        self._mutex = threading.RLock()
        self._subs = []
        self._sig = None            # (inode, mtime_ns) — survives 1 s mtime granularity
        self.data = defaults()
        self.reload()

    # ── io ────────────────────────────────────────────────────────────
    def reload(self):
        with self._mutex:
            raw = {}
            try:
                with open(self.path) as f:
                    raw = json.load(f)
            except FileNotFoundError:
                pass
            except Exception as e:
                print(f"! {self.path}: {e}; using defaults", file=sys.stderr)
            self.data = {k: coerce(k, raw.get(k, s["default"])) for k, s in SCHEMA.items()}
            self._remember_stat()
            return self.data

    def _remember_stat(self):
        try:
            st = os.stat(self.path)
            self._sig = (st.st_ino, st.st_mtime_ns)
        except OSError:
            self._sig = None

    def save(self):
        with self._mutex:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.lockfile, "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)      # one writer at a time
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.data, f, indent=2, sort_keys=True)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            self._remember_stat()

    # ── access ────────────────────────────────────────────────────────
    def get(self, key, fallback=None):
        if key not in SCHEMA:
            raise KeyError(key)
        with self._mutex:
            if key in self.data:
                return self.data[key]
            return SCHEMA[key]["default"] if fallback is None else fallback

    def set(self, key, value):
        if key not in SCHEMA:
            raise KeyError(key)
        with self._mutex:
            old = self.data.get(key)
            new = coerce(key, value)
            if new == old:
                return False
            self.data[key] = new
            try:
                self.save()
            except OSError as e:
                self.data[key] = old
                print(f"! could not save {key}: {e}", file=sys.stderr)
                return False
            for cb in self._subs:
                try:
                    cb(key, new)
                except Exception as e:
                    print(f"! subscriber failed for {key}: {e}", file=sys.stderr)
            return True

    def update(self, mapping):
        return {k: self.set(k, v) for k, v in mapping.items() if k in SCHEMA}

    # ── change notification ───────────────────────────────────────────
    def subscribe(self, cb):
        self._subs.append(cb)

    def watch(self, interval=0.5):
        """Poll inode+mtime (cheap, no dependency). Catches edits from other processes."""
        def run():
            while True:
                time.sleep(interval)
                try:
                    st = os.stat(self.path)
                    sig = (st.st_ino, st.st_mtime_ns)
                except OSError:
                    continue
                if sig == self._sig:
                    continue
                before = dict(self.data)
                self.reload()
                for k, v in self.data.items():
                    if before.get(k) != v:
                        for cb in self._subs:
                            try:
                                cb(k, v)
                            except Exception as e:
                                print(f"! subscriber failed for {k}: {e}", file=sys.stderr)
        threading.Thread(target=run, daemon=True, name="cfg-watch").start()

    def dump(self):
        out = {}
        for k, spec in SCHEMA.items():
            out.setdefault(spec["section"], {})[k.split(".", 1)[1]] = dict(
                value=self.get(k), **{kk: vv for kk, vv in spec.items() if kk != "section"})
        return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="SomaBox settings")
    ap.add_argument("cmd", choices=["list", "get", "set", "reset", "defaults"])
    ap.add_argument("key", nargs="?")
    ap.add_argument("value", nargs="?")
    a = ap.parse_args()

    if a.cmd == "defaults":                 # no file read, no permissions needed
        print(json.dumps(defaults(), indent=2, sort_keys=True))
        raise SystemExit(0)

    c = Config()
    if a.cmd == "list":
        print(json.dumps(c.dump(), indent=2))
    elif a.cmd == "get":
        print(c.get(a.key))
    elif a.cmd == "set":
        print("changed" if c.set(a.key, a.value) else "unchanged")
    elif a.cmd == "reset":
        c.data = defaults()
        c.save()
        print("reset")
