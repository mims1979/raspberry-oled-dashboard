#!/usr/bin/env python3
"""3x SH1106 I2C (128x64) dashboard for Raspberry Pi 5.

Display 1 (i2c-1): Proxmox nodes + guests
Display 2 (i2c-2): Sonarr recent episode imports
Display 3 (i2c-3): Radarr recent movie imports

Each screen: static header (2 rows) + scrolling region. Text uses the
DejaVuSans TTF bundled in fonts/ (scalable — DASH_FONT_SIZE env var,
default 8; rows are laid out at font size + 1 px of spacing, so a larger
font automatically takes fewer rows). Status lines get large filled
arrow indicators drawn in the left margin for visibility from a
distance: up arrow = running / new import, down arrow = stopped.
Missing displays are skipped and retried automatically. Run as a systemd service.

Driver: these 1.3" 128x64 modules are SH1106 controllers (NOT SSD1306 —
SSD1306 driver code renders shifted/garbage on them). Driver is selectable via the
OLED_DRIVER env var (default sh1106) in case a batch ships a different IC.
Verify with:  python3 dashboard.py --test
"""
import json
import math
import os
import random
import re
import subprocess
import urllib.request
import time
import threading
import sys
from flask import Flask, request, jsonify
from datetime import datetime, timezone
app = Flask(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.environ.get("DASH_ENV", os.path.join(HERE, ".env"))
try:
    from PIL import ImageFont
except ImportError:
    ImageFont = None
ADDR_DEFAULT = int(os.environ.get("DASH_ADDR", "0x3C"), 16)
WIDTH, HEIGHT = 128, 64
HEADER_ROWS = 2
TICK_S = 0.1  # main loop period (10 fps); speeds below are per-second
SCROLL_SPEED = 1.0  # lines per second for the continuous scroll
LOOP_SPEED = 12.0  # px per second for horizontal title loop
VIEW_HOLD_S = 60  # how long each TV view (recent vs upcoming) holds
SCREENSAVER_S = int(os.environ.get("DASH_SAVER", "30"))  # seconds per wrap loop
SCROLL_PAUSE_ROWS = 6  # extra render ticks of pause at each scroll wrap
FETCH_INTERVALS = {"pve": 60, "sonarr": 300, "radarr": 300}
PAGES_HOLD_S = 30.0  # how long each page holds when a display cycles multiple pages
CFG = {}
try:
    for line in open(ENV_FILE):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            CFG[k.strip()] = v.strip().strip('"').strip("'")
except FileNotFoundError:
    pass

# ------------------------------------------------------------------ fonts
# TTF from the repo (scalable). PITCH = font size + ~1 px spacing between
# lines; SCROLL_ROWS is how many rows fit under the 2-row header, so a
# larger font simply yields fewer rows.
FONT_NAME = os.environ.get("DASH_FONT", CFG.get("DASH_FONT", "fonts/DejaVuSans.ttf"))
try:
    FONT_SIZE = int(os.environ.get("DASH_FONT_SIZE", CFG.get("DASH_FONT_SIZE", "8")))
except ValueError:
    FONT_SIZE = 8
PITCH = FONT_SIZE + 2  # row height: DejaVu's ink at 8px is ~10px tall, so +1 bleeds into the next row
SCROLL_ROWS = max(1, HEIGHT // PITCH - HEADER_ROWS)
# Char budget: assume each char is FONT_SIZE px wide (DejaVu's actual
# advance is ~0.6x that), so fit() can never overflow the 128px width.
COLS = max(4, WIDTH // FONT_SIZE)
ARROW_W = WIDTH - 12  # px budget for text next to the arrow margin


def _load_font(name, size):
    if ImageFont is None:
        return None
    path = name if os.path.isabs(name) else os.path.join(HERE, name)
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return None


FONT = _load_font(FONT_NAME, FONT_SIZE)
FONT_BOLD = _load_font(FONT_NAME.replace(".ttf", "-Bold.ttf"), FONT_SIZE) or FONT
# The SSD1306 panels have a physical header strip that crowds the top rows, so
# their header (title/subtitle) is drawn smaller than the body text to clear it.
HDR_SSD_SIZE = max(5, FONT_SIZE - 2)
HDR_SSD = _load_font(FONT_NAME, HDR_SSD_SIZE)
HDR_SSD_BOLD = _load_font(FONT_NAME.replace(".ttf", "-Bold.ttf"), HDR_SSD_SIZE) or HDR_SSD

DRIVER = os.environ.get("OLED_DRIVER", CFG.get("OLED_DRIVER", "sh1106")).strip().lower()
if DRIVER not in ("sh1106", "ssd1306"):
    raise SystemExit(f"OLED_DRIVER must be sh1106 or ssd1306 (got {DRIVER!r})")
# luma's sh1106 init sets contrast 0x7F, which is nearly invisible on these
# modules; a known-good standalone script sets 255. Override via OLED_CONTRAST.
_raw_contrast = os.environ.get("OLED_CONTRAST", CFG.get("OLED_CONTRAST", "255"))
try:
    CONTRAST = int(_raw_contrast)
except ValueError:
    raise SystemExit(f"OLED_CONTRAST must be an integer (got {_raw_contrast!r})")

# Per-screen display model: driver + resolution, selectable per port from
# the web GUI (models_map). OLED_DRIVER sets the default model for ports
# 1-3; port 4 (the new ELEGOO SSD1306 128x64 on i2c-0) defaults to ssd1306-128x64.
MODELS = {
    "sh1106-128x64":  {"driver": "sh1106", "width": 128, "height": 64},
    "ssd1306-128x64": {"driver": "ssd1306", "width": 128, "height": 64},
    "ssd1306-128x32": {"driver": "ssd1306", "width": 128, "height": 32},
    "ssd1306-96x64":  {"driver": "ssd1306", "width": 96, "height": 64},
}
PORTS = (1, 2, 3, 4)
PORT_BUSES = {1: 1, 2: 2, 3: 3, 4: 0}  # logical port -> i2c bus number
DEFAULT_MODEL = {
    p: (f"{DRIVER}-128x64" if p in (1, 2, 3) else "ssd1306-128x64") for p in PORTS
}


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


# ---------------------------------------------------------------- data fetch
def http_json(url, key=None):
    req = urllib.request.Request(url)
    if key:
        req.add_header("X-Api-Key", key)
    return json.load(urllib.request.urlopen(req, timeout=20))


def pve_json(path):
    cmd = [
        "curl", "-sk", "--max-time", "20",
        "-H", f"Authorization: PVEAPIToken={CFG['PVE_TOKEN']}",
        CFG["PVE_URL"] + path,
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return json.loads(out.stdout)


def fit(s, w=None, font=None):
    """Truncate to a pixel budget using the TTF's real metrics, so a line
    fills the display width instead of a conservative char count."""
    s = (s or "").strip()
    if not s:
        return ""
    f = font or FONT
    limit = WIDTH - 2 if w is None else w
    if f is None or not hasattr(f, "getlength"):
        n = max(4, int(limit / max(1, FONT_SIZE * 0.6)))
        return s if len(s) <= n else s[: n - 1] + "."
    if f.getlength(s) <= limit:
        return s
    for i in range(len(s), 0, -1):
        if f.getlength(s[:i] + "…") <= limit:
            return s[:i] + "…"
    return "…"


ARROW_UP = "\u25b2"    # filled triangle, points up
ARROW_DOWN = "▼"  # filled triangle, points down


def arrow_line(marker, text):
    """Line prefixed with a status marker. The renderer strips the marker
    and draws the triangle itself (crisp at any size, no glyph needed in
    the font), then draws the remaining text after the arrow column."""
    return marker + fit(text, ARROW_W)


def build_pve_lines():
    lines = []
    nodes = [n for n in pve_json("/api2/json/cluster/status")["data"] if n.get("type") == "node"]
    for n in nodes:
        if not n.get("online"):
            continue
        name = n["name"]
        lxc = pve_json(f"/api2/json/nodes/{name}/lxc")["data"]
        qemu = pve_json(f"/api2/json/nodes/{name}/qemu")["data"]
        up = sum(1 for g in lxc if g.get("status") == "running")
        up += sum(1 for g in qemu if g.get("status") in ("running", "paused"))
        lines.append(fit(name))
        lines.append(fit(f"CT:{len(lxc)} VM:{len(qemu)} UP:{up}"))
        for g in sorted(lxc + qemu, key=lambda g: g["vmid"]):
            m = ARROW_UP if g.get("status") in ("running", "paused") else ARROW_DOWN
            lines.append(arrow_line(m, f"{g['vmid']} {g.get('name', '')}"))
    if not lines:
        lines = ["Proxmox:", "no nodes online"]
    return [lines]


_QUALITY_RE = re.compile(
    r"^(\d{4}|\d+p|4k|uhd|fhd|h\.?26[45]|x26[45]|web(dl|rip)?|hdr(10(\+)?)?|"
    r"dvdrip|hdtv|bluray|blu-ray?|remux|remix|remastered|ddp5\.1|atmos|dual|audio|"
    r"10bit|proper|repack|internal|ezrg|brdr|tbd|webrip|"
    r"mkv|avi|mp4|m4v|webm|flv)$", re.I)


def _quality_tokens(text):
    """Split on dots/spaces/hyphens and drop quality/codec/year tags."""
    out = []
    for tok in re.split(r"[._ ]+", text):
        for piece in tok.split("-"):
            if piece and not _QUALITY_RE.match(piece):
                out.append(piece)
    return out


def _episode_parts(fname):
    """'Show - S06E09 - Title WEBRip-1080p.mkv' -> (season, episode, title)."""
    m = re.search(r"S(\d{1,2})E(\d{1,3})", fname, re.I)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), " ".join(_quality_tokens(fname[m.end():]))


def _clean_movie(fname):
    """'Proxies.2026.1080p.WEBRip.mkv' -> 'Proxies' (title only, fallback)."""
    base = fname.split("/")[-1]
    base = re.sub(r"[().\[]\s*\d{4}\s*[)\]]", "", base)
    return " ".join(_quality_tokens(base)) or base


def build_sonarr_lines():
    """Lines: series title, then SxxExx + episode name for each recent import.

    Structured fields from the Sonarr API (series id_map + /episode/{id}):
    seasonNumber, episodeNumber, title — filename regex is only a last resort
    if an episode record was already deleted.
    """
    series = http_json(CFG["SONARR_URL"] + "/api/v3/series", CFG["SONARR_API_KEY"])
    id_map = {s["id"]: s["title"] for s in series}
    hist = http_json(CFG["SONARR_URL"] + "/api/v3/history?limit=30", CFG["SONARR_API_KEY"])
    recs = hist["records"] if isinstance(hist, dict) else hist
    imports = []
    seen = set()
    for h in recs:
        if h.get("eventType") not in ("episodeImported", "downloadFolderImported"):
            continue
        eid = h.get("episodeId")
        if eid in seen:
            continue
        seen.add(eid)
        imports.append((eid, h))
    lines = []
    for eid, h in imports:
        lines.append(fit(id_map.get(h.get("seriesId"), f"#{h.get('seriesId')}")))
        ep = http_json(f"{CFG['SONARR_URL']}/api/v3/episode/{eid}", CFG["SONARR_API_KEY"])
        if isinstance(ep, dict) and ep.get("episodeNumber"):
            ssn, epp, title = ep["seasonNumber"], ep["episodeNumber"], ep.get("title") or ""
            lines.append("  " + f"S{ssn:02d}E{epp:02d}" + (f" - {title}" if title else ""))
        else:  # episode record gone — fall back to the filename
            fname = ((h.get("data") or {}).get("importedPath") or h.get("sourceTitle") or "").split("/")[-1]
            parts = _episode_parts(fname)
            lines.append("  " + (f"S{parts[0]:02d}E{parts[1]:02d}" + (f" - {parts[2]}" if parts and parts[2] else "") if parts else fname))
    views = [lines] if lines else [["no recent imports"]]
    # second view for the TV page: next episodes in air (the screen alternates
    # between the recent-imports view and this one)
    try:
        up_lines = []
        for e in http_json(CFG["SONARR_URL"] + "/api/v3/episode?sortOrder=asc", CFG["SONARR_API_KEY"]):
            d = e.get("airDate")
            if not d:
                continue
            if datetime.fromisoformat(d.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                continue
            title = e.get("title") or ""
            up_lines.append(fit((e.get("series") or {}).get("title") or f"#{e.get('seriesId')}"))
            up_lines.append("  " + f"S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}" + (f" - {title}" if title else ""))
            if len(up_lines) >= 12:
                break
        if up_lines:
            views.append(up_lines)
    except Exception:
        pass
    return views


def build_radarr_lines():
    """Lines: one per recent import — just the movie title."""
    movies = http_json(CFG["RADARR_URL"] + "/api/v3/movie", CFG["RADARR_API_KEY"])
    id_map = {m["id"]: m["title"] for m in movies}
    hist = http_json(CFG["RADARR_URL"] + "/api/v3/history?limit=30", CFG["RADARR_API_KEY"])
    recs = hist["records"] if isinstance(hist, dict) else hist
    lines, seen = [], set()
    for h in recs:
        if h.get("eventType") not in ("movieImported", "downloadFolderImported"):
            continue
        mid = h.get("movieId")
        if mid in seen:
            continue
        seen.add(mid)
        title = id_map.get(mid) or _clean_movie(h.get("sourceTitle") or "")
        lines.append(title)
    if not lines:
        lines = ["no recent imports"]
    return [lines]


BUILDERS = {
    "pve": (build_pve_lines, ["waiting..."]),
    "sonarr": (build_sonarr_lines, ["waiting..."]),
    "radarr": (build_radarr_lines, ["waiting..."]),
}

# ------------------------------------------------------------------ screens
class Screen:
    def __init__(self, port, bus, addr, title, model):
        self.port = port
        self.bus = bus
        self.addr = addr
        self.model = model
        self.driver = MODELS[model]["driver"]
        self.width = MODELS[model]["width"]
        self.height = MODELS[model]["height"]
        self.title = title
        self.subtitle = ""
        # per-model header font: SSD1306 header shrinks to clear the strip
        if self.model.startswith("ssd1306"):
            # SSD1306 dual-color (yellow/blue): smaller header font (7px) for
            # the yellow band, and content starts below the band + dark seam.
            # Measured from a full-white calibration photo of this panel:
            # yellow band ~15.4 rows, dark seam ~1.3 rows of the 64 rows, so
            # content at y=17 clears the seam (y=11 bled into the yellow).
            self.hdr_font, self.hdr_font_bold = HDR_SSD, HDR_SSD_BOLD
            self.content_y = 17
        else:
            self.hdr_font, self.hdr_font_bold = FONT, FONT_BOLD
            self.content_y = PITCH  # one header row under the title
        self.views = []
        self.pos, self.loop_x = 0.0, 0.0
        # multi-page cycle state: page_key = current pages list, page_idx the
        # page on screen, page_next the moment the next page comes up
        self.page_key, self.page_idx, self.page_next = None, 0, 0.0
        self._views_id = None
        self._still = 0
        self._vi, self._next_view = 0, 0.0
        self.off = False  # "off" page: only a 1px power dot, no content
        self.saver_until = 0.0
        self.saver_force = False  # "saver" page: screensaver is the only content
        self.saver_style = "none"
        self.snow = None
        self.jiggle = None  # per-breast spring state for the jiggle saver
        self._last_key = None  # last drawn frame key; skip unchanged frames
        self.display = None
        self.state = "pending"  # pending | ok | down
        self.next_connect = 0.0

    def connect(self):
        if self.display is not None:
            return True
        try:
            from luma.core.interface.serial import i2c
            from luma.oled.device import sh1106, ssd1306
            cls = {"sh1106": sh1106, "ssd1306": ssd1306}[self.driver]
            serial = i2c(port=self.bus, address=self.addr)
            display = cls(serial, width=self.width, height=self.height)
            # match the known-good script's order: show() then contrast(255)
            display.show()
            display.contrast(CONTRAST)
            # blank frame to confirm the device answers
            from luma.core.render import canvas
            with canvas(display) as drv:
                drv.text((0, 0), " " * COLS, font=FONT, fill="white")
            self.display = display
            self.state = "ok"
            log(f"screen {self.title} attached (i2c-{self.bus} @{self.addr:#04x} model={self.model})")
            return True
        except Exception as e:
            self.state = "pending"
            log(f"screen {self.title} (i2c-{self.port}): {type(e).__name__}: {e}")
            return False

    def _draw_arrow(self, drv, up, y):
        """Filled triangle in the left margin (px 1-7), scales with the
        font size so the indicator stays proportionate when resized."""
        n = max(5, FONT_SIZE)
        for i in range(n):
            t = i if up else n - 1 - i  # distance from tip
            w = 1 + 2 * (t // 2)        # row width: 1,1,3,3,5,5,7,7
            x0 = 1 + (n - w) // 2
            drv.line([(x0, y + i), (x0 + w - 1, y + i)], fill="white")

    def render(self):
        from luma.core.render import canvas
        if self.state != "ok" or self.display is None:
            return
        now = time.time()
        saver_now = self.saver_force or now < self.saver_until
        if saver_now:
            # screensavers animate: redraw every tick (10 fps)
            self._render_saver()
            self._last_key = None  # force a content redraw when the saver ends
            return
        if self.off:
            # power dot: one lit px so a disabled page visibly has power
            if self._last_key == ("off",):
                return
            with canvas(self.display) as drv:
                drv.rectangle((0, 0, 0, 0), fill="white")
            self._last_key = ("off",)
            return
        # content screens: skip the i2c push when nothing changed
        if getattr(self, "_views_id", None) != id(self.views):
            self._views_id = id(self.views)
            self.pos, self.loop_x, self._still = 0.0, 0.0, 0
            self._vi, self._next_view = 0, now + VIEW_HOLD_S
        views = self.views or [[]]
        nv = len(views)
        # multi-view pages (TV: recent vs upcoming): alternate the views
        if nv > 1 and now >= self._next_view:
            self._vi = (self._vi + 1) % nv
            self._next_view = now + VIEW_HOLD_S
            self._saver_tick()
        view = views[self._vi % nv]
        sub = "Upcoming" if nv > 1 and self._vi > 0 else self.subtitle
        # content starts below the title (and below the subtitle if there is
        # one); on SSD1306 dual-color that means below the yellow band+seam
        top = self.content_y + (PITCH if sub else 0)
        rows = max(1, (self.height - top) // PITCH)
        n = len(view)
        if n > rows:
            # continuous upward scroll: one float line-index, no bounce;
            # wrapping back to the top starts the screensaver
            self.pos += TICK_S * float(settings["scroll_speed"])
            if self.pos >= n:
                self.pos -= n
                self._saver_tick()
            self.loop_x += TICK_S * float(settings["loop_speed"])
            top = int(self.pos)
            visible = [view[(top + i) % n] for i in range(rows)]
        else:
            # fits on one screen: no scroll; saver cycles on a fixed cadence
            self._still += 1
            if self._still >= max(n, 1) + SCROLL_PAUSE_ROWS:
                self._still = 0
                self._saver_tick()
            visible = list(view) + [""] * (rows - n)
        key = (self.pos, id(self.views), self._vi, sub)
        if key == self._last_key:
            return
        scroll_y = top
        with canvas(self.display) as drv:
            drv.text((0, 0), fit(self.title, font=self.hdr_font_bold), fill="white")
            if sub:
                drv.text((0, self.content_y), fit(sub, font=self.hdr_font), fill="white")
            for i, ln in enumerate(visible):
                y = scroll_y + i * PITCH
                if ln[:1] in (ARROW_UP, ARROW_DOWN):
                    self._draw_arrow(drv, ln[:1] == ARROW_UP, y)
                    drv.text((10, y), ln[1:], font=FONT, fill="white")
                elif ln:
                    # lines wider than the screen (episode/movie titles)
                    # loop horizontally across the full width
                    tw = int(FONT.getlength(ln)) if FONT else 0
                    x = self.width - (int(self.loop_x) % (tw + self.width)) if tw > self.width else 0
                    drv.text((x, y), ln, font=FONT, fill="white")
        self._last_key = key

    def _saver_tick(self):
        """One full scroll loop just completed: start the screensaver for
        saver_s if enabled (re-seeds the snow for the tree saver)."""
        if settings["saver_on"]:
            self.saver_until = time.time() + settings["saver_s"]
            W, H = self.width, self.height
            self.snow = [[random.randrange(W), random.randrange(H),
                           10 + random.random() * 12] for _ in range(36)]

    def _render_saver(self):
        """Screensaver for this screen's style: 'tree' (christmas tree +
        snow), 'jiggle' (bouncing breasts), or 'none' (blank). Chosen per
        display via savers_map."""
        if self.saver_style == "none":
            # "none": nothing to animate. A saver-forced page has no other
            # content, so blank it once; a regular page keeps its last frame.
            if self.saver_force and not getattr(self, "_none_blanked", False):
                from luma.core.render import canvas
                with canvas(self.display) as drv:
                    drv.rectangle((0, 0, self.width - 1, self.height - 1),
                                  fill="black")
                self._none_blanked = True
            return
        if self.saver_style == "jiggle":
            self._render_jiggle()
        elif self.saver_style == "full":
            # calibration saver: every pixel lit (static; differential
            # update means no I2C traffic after the first fill)
            from luma.core.render import canvas
            with canvas(self.display) as drv:
                drv.rectangle((0, 0, self.width - 1, self.height - 1),
                              fill="white")
        else:
            self._render_tree()

    def _render_tree(self):
        """Christmas tree + falling snow. Tree is solid horizontal lines
        (cheap, no polygon reliance); snowflakes are 2x2 flakes that wrap
        to the top."""
        from luma.core.render import canvas
        W, H = self.width, self.height
        cx, top, base, base_half = W // 2, 4, min(48, H - 12), 32
        if self.snow is None:
            self.snow = [[random.randrange(W), random.randrange(H),
                           10 + random.random() * 12] for _ in range(36)]
        with canvas(self.display) as drv:
            for y in range(top, base + 1):
                half = int((y - top) * base_half / (base - top))
                drv.line([(cx - half, y), (cx + half, y)], fill="white")
            drv.rectangle((cx - 3, base + 1, cx + 3, base + 8), fill="white")
            drv.line([(0, H - 1), (W - 1, H - 1)], fill="white")
            for fl in self.snow:  # flake = [x, y, px/s]; tick is 0.1s
                fl[1] += fl[2] * 0.1
                if fl[1] >= H:
                    fl[1] -= H
                    fl[0] = random.randrange(W)
                x, y = int(fl[0]), int(fl[1])
                drv.rectangle((x, y, x + 1, y + 1), fill="white")

    # Torso art (128x64): static frame — shoulder curve, tapered sides,
    # clavicle — inside which the filled breasts bounce. Reads as a
    # woman's chest, not two circles.
    _JIGGLE_SHOULDER = [(6, 22), (14, 16), (26, 11), (40, 8), (58, 7),
                        (70, 7), (88, 8), (102, 11), (114, 16), (122, 22)]
    _JIGGLE_SIDE_L = [(6, 22), (8, 34), (10, 46), (13, 58)]
    _JIGGLE_SIDE_R = [(122, 22), (120, 34), (118, 46), (115, 58)]

    def _render_jiggle(self):
        """Bouncing breasts on a woman's torso: static shoulder/side
        outline + clavicle, solid white breasts that bounce, and black
        nipples that lag the bounce on an underdamped spring."""
        from luma.core.render import canvas
        t = time.time()
        if self.jiggle is None:
            # per-breast spring state: [nipple offset, velocity]
            self.jiggle = [[0.0, 0.0], [0.0, 0.0]]
        f, amp, dt = 1.6, 3.0, 0.1  # Hz, bounce px, spring dt (render tick)
        with canvas(self.display) as drv:
            # torso frame: shoulders, tapered sides, clavicle
            for pts in (self._JIGGLE_SHOULDER, self._JIGGLE_SIDE_L,
                        self._JIGGLE_SIDE_R):
                for a, b in zip(pts, pts[1:]):
                    drv.line([a, b])
            drv.line([(50, 12), (63, 11)])
            drv.line([(65, 11), (78, 12)])
            for i, cx in enumerate((42, 86)):
                dy = amp * math.sin(2 * math.pi * f * t)  # chest bounce
                st = self.jiggle[i]
                st[1] += (50.0 * (dy - st[0]) - 4.0 * st[1]) * dt
                st[0] += st[1] * dt
                cy = int(31 + dy)
                # breast: solid white disc
                drv.ellipse((cx - 14, cy - 14, cx + 14, cy + 14), fill="white")
                # nipple: black dot, rides the lagged spring
                ny = int(34 + st[0])
                drv.ellipse((cx - 2, ny - 2, cx + 2, ny + 2), fill="black")


TITLES = {"pve": "Proxmox:", "sonarr": "TV", "radarr": "Movies",
          "off": "", "saver": ""}
SUBTITLES = {"pve": "", "sonarr": "", "radarr": "", "off": "", "saver": ""}

# Persistent config: per-port page mapping + runtime settings, stored as
# config.json next to dashboard.py (not committed). /api/config reads and
# writes it, so changes survive reboots and process restarts.
CONFIG_FILE = os.path.join(HERE, "config.json")
DEFAULT_SETTINGS = {
    "scroll_speed": SCROLL_SPEED,       # lines per second, continuous scroll
    "loop_speed": LOOP_SPEED,           # px per second, horizontal title loop
    "saver_on": True,                     # screensaver after each full scroll loop
    "saver_s": SCREENSAVER_S,             # seconds the screensaver stays up
    "fetch_pve": FETCH_INTERVALS["pve"],  # data refresh intervals
    "fetch_sonarr": FETCH_INTERVALS["sonarr"],
    "fetch_radarr": FETCH_INTERVALS["radarr"],
}


def pages_for(value):
    """Split a display's page value ("pve" or "pve,sonarr") into an ordered
    list of pages. A display assigned multiple pages cycles through them
    every PAGES_HOLD_S seconds."""
    if isinstance(value, str):
        out = []
        for part in value.split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
        return out or ["pve"]
    return [value]


def _load_config():
    screens_map, settings, saver_map, models_map = {}, dict(DEFAULT_SETTINGS), {}, {}
    try:
        with open(CONFIG_FILE) as fh:
            saved = json.load(fh)
        for k, v in (saved.get("screens") or {}).items():
            try:
                port = int(k)
            except (TypeError, ValueError):
                continue
            # screens may hold a comma list ("pve,sonarr") — keep it if every
            # part is a known page (pages_for normalizes and dedupes)
            if port in PORTS and all(
                    p in BUILDERS or p in ("off", "saver")
                    for p in pages_for(v)):
                screens_map[port] = ",".join(pages_for(v))
        for k, v in (saved.get("settings") or {}).items():
            if k not in DEFAULT_SETTINGS:
                continue
            try:
                v = bool(v) if isinstance(DEFAULT_SETTINGS[k], bool) else float(v)
                if not 0 <= v < 1e6:
                    raise ValueError
                settings[k] = v
            except (TypeError, ValueError):
                continue
        for k, v in (saved.get("savers") or {}).items():
            try:
                port = int(k)
            except (TypeError, ValueError):
                continue
            if port in PORTS and v in SAVER_STYLES:
                saver_map[port] = v
        for k, v in (saved.get("models") or {}).items():
            try:
                port = int(k)
            except (TypeError, ValueError):
                continue
            if port in PORTS and v in MODELS:
                models_map[port] = v
    except Exception:
        pass
    for p in PORTS:
        models_map.setdefault(p, DEFAULT_MODEL[p])
        screens_map.setdefault(p, "off" if p == 4 else "pve")
    return screens_map, settings, saver_map, models_map


SAVER_STYLES = ("tree", "jiggle", "none", "full")  # screensaver styles, per-display

config_map, settings, saver_map, models_map = _load_config()


def _save_config():
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({
                "screens": {str(k): v for k, v in config_map.items()},
                "settings": settings,
                "savers": {str(k): v for k, v in saver_map.items()},
                "models": {str(k): v for k, v in models_map.items()},
            }, fh, indent=2)
        os.replace(tmp, CONFIG_FILE)
    except Exception as e:
        log(f"config save failed: {e}")

def _serve_html(name):
    try:
        with open(os.path.join(HERE, name)) as fh:
            return fh.read(), 200, {"Content-Type": "text/html"}
    except FileNotFoundError:
        return f"{name} missing", 404


@app.route('/')
def index():
    """Web config page — display page assignment + timing."""
    return _serve_html("web.html")


@app.route('/docs')
def docs():
    """Static documentation page."""
    return _serve_html("docs.html")


@app.route('/docs/wiring-schematic.svg')
def docs_schematic():
    """Wiring schematic SVG."""
    try:
        with open(os.path.join(HERE, "docs", "wiring-schematic.svg"), "rb") as fh:
            return fh.read(), 200, {"Content-Type": "image/svg+xml"}
    except FileNotFoundError:
        return "schematic missing", 404

@app.route('/api/screens')
def get_screens():
    resp = []
    for s in screens:
        resp.append({'port': s.port, 'bus': s.bus, 'addr': s.addr,
                     'connected': s.state == 'ok', 'title': s.title,
                     'model': s.model})
    return jsonify(resp)

@app.route('/api/probe')
def probe():
    """Scan the i2c buses for known OLED addresses so the GUI can show what
    is physically attached to each port."""
    import smbus2
    result = {}
    for bus in sorted(set(PORT_BUSES.values())):
        found = []
        try:
            m = smbus2.SMBus(bus)
            for addr in (0x3A, 0x3C, 0x3D):
                try:
                    m.write_byte_data(addr, 0x00, 0x00)
                    m.read_byte_data(addr, 0x00)
                    found.append(f"0x{addr:02X}")
                except Exception:
                    pass
            m.close()
        except Exception:
            pass
        result[f"i2c-{bus}"] = found
    return jsonify(result)

@app.route('/api/config', methods=['GET', 'POST'])
def get_set_config():
    if request.method == 'GET':
        return jsonify({
            "screens": {str(k): v for k, v in config_map.items()},
            "savers": {str(k): v for k, v in saver_map.items()},
            "models": {str(k): v for k, v in models_map.items()},
            "settings": settings,
        })
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return 'Invalid data', 400
    # Accept either nested {"screens": {...}, "settings": {...}, ...} or a
    # legacy flat {"1": "pve", "2": "off", ...} port->page mapping.
    nested = any(isinstance(data.get(k), dict)
                 for k in ("screens", "savers", "models", "settings"))
    if nested:
        screens_in = data.get("screens", {}) if isinstance(data.get("screens"), dict) else {}
        settings_in = data.get("settings", {}) if isinstance(data.get("settings"), dict) else {}
        savers_in = data.get("savers", {}) if isinstance(data.get("savers"), dict) else {}
        models_in = data.get("models", {}) if isinstance(data.get("models"), dict) else {}
    else:
        screens_in = data
        settings_in, savers_in, models_in = {}, {}, {}
    for k, v in screens_in.items():
        try:
            port = int(k)
            if port not in PORTS:
                return f"Unknown port {port}", 400
            v = str(v)
            parts = [p.strip() for p in v.split(",") if p.strip()]
            if not parts or any(p not in BUILDERS and p not in ("off", "saver")
                                 for p in parts):
                return f"Invalid output {v}", 400
            config_map[port] = ",".join(dict.fromkeys(parts))
        except (TypeError, ValueError):
            return f'Invalid port {k}', 400
    for k, v in savers_in.items():
        try:
            port = int(k)
            if port not in PORTS or v not in SAVER_STYLES:
                return f'Invalid saver for display {k}', 400
            saver_map[port] = v
        except (TypeError, ValueError):
            return f'Invalid saver port {k}', 400
    for k, v in models_in.items():
        try:
            port = int(k)
            if port not in PORTS:
                return f'Unknown port {port}', 400
            if v not in MODELS:
                return f'Invalid model {v}', 400
            models_map[port] = v
        except (TypeError, ValueError):
            return f'Invalid model port {k}', 400
    for k, v in settings_in.items():
        if k not in DEFAULT_SETTINGS:
            return f'Unknown setting {k}', 400
        try:
            v = bool(v) if isinstance(DEFAULT_SETTINGS[k], bool) else float(v)
            if not 0 <= v < 1e6:
                raise ValueError
            settings[k] = v
        except (TypeError, ValueError):
            return f'Invalid value for setting {k}', 400
    _save_config()
    return jsonify({
        "screens": {str(k): v for k, v in config_map.items()},
        "savers": {str(k): v for k, v in saver_map.items()},
        "models": {str(k): v for k, v in models_map.items()},
        "settings": settings,
    })
screens = []


def make_screens():
    screens = []
    for port in PORTS:
        bus = PORT_BUSES[port]
        env_port = os.environ.get(f"PORT{port}_ADDR") or CFG.get(f"PORT{port}_ADDR")
        addr = int(env_port, 16) if env_port else ADDR_DEFAULT
        model = models_map.get(port, DEFAULT_MODEL[port])
        screens.append(Screen(port, bus, addr, "", model))
    return screens


def main():
    global screens
    screens = make_screens()
    data = {}
    for name, (_, placeholders) in BUILDERS.items():
        data[name] = {"views": [list(placeholders)], "ts": 0.0}

    log(f"dashboard starting: font={FONT_NAME}@{FONT_SIZE} pitch={PITCH} rows={SCROLL_ROWS}, screens={[config_map.get(s.port, 'pve') for s in screens]}")
    while True:
        now = time.time()
        # fetch (staggered); config_map read live so /api/config remaps apply
        active = set()
        for s in screens:
            active.update(pages_for(config_map.get(s.port, "pve")))
        for name in active:
            if name not in BUILDERS:
                continue  # "off" / "saver" pages fetch nothing
            fn, _ = BUILDERS[name]
            if now - data[name]["ts"] >= settings[f"fetch_{name}"]:
                try:
                    data[name]["views"] = fn()
                    data[name]["ts"] = now
                except Exception as e:
                    log(f"{name} fetch error: {type(e).__name__}: {e}")
        # render / retry connections
        for s in screens:
            if s.state != "ok":
                if now >= s.next_connect:
                    s.next_connect = now + 60
                    s.connect()
            pages = pages_for(config_map.get(s.port, "pve"))
            if len(pages) > 1:
                # multiple pages assigned: cycle, one every PAGES_HOLD_S
                if pages != s.page_key:
                    s.page_key, s.page_idx = pages, 0
                    s.page_next = now + PAGES_HOLD_S
                elif now >= s.page_next:
                    s.page_idx = (s.page_idx + 1) % len(pages)
                    s.page_next = now + PAGES_HOLD_S
                output = pages[s.page_idx % len(pages)]
            else:
                s.page_key, s.page_idx, s.page_next = pages, 0, 0.0
                output = pages[0]
            s.off = output == "off"
            s.saver_force = output == "saver"  # "saver" page: saver is the content
            s.saver_style = saver_map.get(s.port, "none")
            s.title = TITLES.get(output, "")
            s.subtitle = SUBTITLES.get(output, "")
            s.views = data[output]["views"] if output in BUILDERS else []
            s.render()
        time.sleep(0.1)  # render tick: 10 fps so the savers animate


def test_pattern(screen):
    """Draw a verification pattern: full white frame, then a border + all
    8 text pages. Leaves readable text on screen. With the WRONG driver
    class (e.g. ssd1306 on an SH1106 chip) the text renders shifted/garbled."""
    from luma.core.render import canvas
    display, W, H = screen.display, screen.width, screen.height
    pages = max(1, H // 8)
    with canvas(display) as drv:
        drv.rectangle((0, 0, W - 1, H - 1), fill="white")
    time.sleep(1)
    with canvas(display) as drv:
        drv.line([(0, 0), (W - 1, 0)], fill="white")
        drv.line([(0, H - 1), (W - 1, H - 1)], fill="white")
        drv.line([(0, 0), (0, H - 1)], fill="white")
        drv.line([(W - 1, 0), (W - 1, H - 1)], fill="white")
        for page in range(pages):
            drv.text((4, page * 8), f"p{page} ABCdef 0123", font=FONT, fill="white")


def test_mode():
    for port in PORTS:
        bus = PORT_BUSES[port]
        env_port = os.environ.get(f"PORT{port}_ADDR") or CFG.get(f"PORT{port}_ADDR")
        addr = int(env_port, 16) if env_port else ADDR_DEFAULT
        model = models_map.get(port, DEFAULT_MODEL[port])
        screen = Screen(port, bus, addr, "TEST", model)
        if screen.connect():
            test_pattern(screen)
            log(f"i2c-{bus}: display OK with {model}")
        else:
            log(f"i2c-{bus}: no display at 0x{addr:02X} (model {model})")
    log(f"done - if a pattern looked shifted/garbled, try the other driver: OLED_DRIVER=ssd1306")


if __name__ == "__main__":
    if "--test" in sys.argv:
        test_mode()
    else:
        # start API server in background thread
        threading.Thread(target=app.run, kwargs={'host': '0.0.0.0', 'port': 8000}, daemon=True).start()
        main()
