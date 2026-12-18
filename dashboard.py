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
SCROLL_STEP_S = 2.5
SCREENSAVER_S = int(os.environ.get("DASH_SAVER", "30"))  # seconds per wrap loop
SCROLL_PAUSE_ROWS = 6  # extra render ticks of pause at each scroll wrap
FETCH_INTERVALS = {"pve": 60, "sonarr": 300, "radarr": 300}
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
PITCH = FONT_SIZE + 1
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
    return lines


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
            lines.append(fit(f"S{ssn:02d}E{epp:02d}" + (f" - {title}" if title else "")))
        else:  # episode record gone — fall back to the filename
            fname = ((h.get("data") or {}).get("importedPath") or h.get("sourceTitle") or "").split("/")[-1]
            parts = _episode_parts(fname)
            lines.append(fit(f"S{parts[0]:02d}E{parts[1]:02d}" + (f" - {parts[2]}" if parts and parts[2] else "")) if parts else fit(fname))
    return lines or ["no recent imports"]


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
        lines.append(fit(title))
    if not lines:
        lines = ["no recent imports"]
    return lines


BUILDERS = {
    "pve": (build_pve_lines, ["Proxmox:", "waiting..."]),
    "sonarr": (build_sonarr_lines, ["waiting..."]),
    "radarr": (build_radarr_lines, ["waiting..."]),
}

# ------------------------------------------------------------------ screens
class Screen:
    def __init__(self, port, addr, title):
        self.port = port
        self.addr = addr
        self.title = title
        self.subtitle = ""
        self.lines = []
        self.off = False  # "off" page: only a 1px power dot, no content
        self.saver_until = 0.0
        self.saver_force = False  # "saver" page: screensaver is the only content
        self.saver_style = "none"
        self.snow = None
        self.jiggle = None  # per-breast spring state for the jiggle saver
        self._step = None  # ping-pong scroll position (index of top row)
        self._dir = 1  # +1 scrolling down, -1 back up
        self._still = 0  # ticks of a static (fits-on-screen) list
        self._lines_id = None  # identity of the current lines list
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
            cls = {"sh1106": sh1106, "ssd1306": ssd1306}[DRIVER]
            serial = i2c(port=self.port, address=self.addr)
            display = cls(serial, width=128, height=64)
            # match the known-good script's order: show() then contrast(255)
            display.show()
            display.contrast(CONTRAST)
            # blank frame to confirm the device answers
            from luma.core.render import canvas
            with canvas(display) as drv:
                drv.text((0, 0), " " * COLS, font=FONT, fill="white")
            self.display = display
            self.state = "ok"
            log(f"screen {self.title} attached (i2c-{self.port} @{self.addr:#04x})")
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

    def render(self, offset):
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
        # content screens: skip the i2c push when nothing changed
        key = (offset, self.off, id(self.lines), self.title, self.subtitle)
        if key == self._last_key:
            return
        if self.off:
            # power dot: one lit px so a disabled page visibly has power
            with canvas(self.display) as drv:
                drv.rectangle((0, 0, 0, 0), fill="white")
            self._last_key = key
            return
        hdr_rows = (1 if self.title else 0) + (1 if self.subtitle else 0)
        rows = max(1, HEIGHT // PITCH - hdr_rows)
        visible = []
        if self.lines:
            n = len(self.lines)
            if getattr(self, "_lines_id", None) != id(self.lines):
                self._lines_id = id(self.lines)
                self._step, self._dir, self._still = 0, 1, 0
            max_step = max(0, n - rows)
            if self._step is None:
                self._step, self._dir = 0, 1
            if self._step > max_step:
                self._step = 0
            if max_step > 0:
                # ping-pong: scroll down to the end, back up to the top —
                # the window always shows rows of content (no blank
                # header-only gaps), and a completed loop starts the saver
                self._step += self._dir
                if self._step >= max_step:
                    self._step = max_step
                    self._dir = -1
                    self._saver_tick()
                elif self._step <= 0:
                    self._dir = 1
            else:
                # fits on one screen: no scroll; saver cycles on a fixed cadence
                self._still = getattr(self, "_still", 0) + 1
                if self._still >= max(n, 1) + SCROLL_PAUSE_ROWS:
                    self._still = 0
                    self._saver_tick()
            visible = self.lines[self._step : self._step + rows]
        pad = [""] * (rows - len(visible))
        scroll_y = hdr_rows * PITCH
        with canvas(self.display) as drv:
            drv.text((0, 0), fit(self.title, font=FONT_BOLD), fill="white")
            drv.text((0, PITCH), fit(self.subtitle), fill="white")
            for i, ln in enumerate(visible + pad):
                y = scroll_y + i * PITCH
                if ln[:1] in (ARROW_UP, ARROW_DOWN):
                    self._draw_arrow(drv, ln[:1] == ARROW_UP, y)
                    drv.text((10, y), ln[1:], font=FONT, fill="white")
                elif ln:
                    drv.text((0, y), ln, font=FONT, fill="white")
        self._last_key = key

    def _saver_tick(self):
        """One full scroll loop just completed: start the screensaver for
        saver_s if enabled (re-seeds the snow for the tree saver)."""
        if settings["saver_on"]:
            self.saver_until = time.time() + settings["saver_s"]
            W, H = WIDTH, HEIGHT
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
                    drv.screen(0)
                self._none_blanked = True
            return
        if self.saver_style == "jiggle":
            self._render_jiggle()
        else:
            self._render_tree()

    def _render_tree(self):
        """Christmas tree + falling snow. Tree is solid horizontal lines
        (cheap, no polygon reliance); snowflakes are 2x2 flakes that wrap
        to the top."""
        from luma.core.render import canvas
        W, H = WIDTH, HEIGHT
        cx, top, base, base_half = W // 2, 4, 48, 32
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


TITLES = {"pve": "Proxmox:", "sonarr": "", "radarr": "",
          "off": "", "saver": ""}
SUBTITLES = {"pve": "nodes & guests", "sonarr": "",
             "radarr": "", "off": "", "saver": ""}

# Persistent config: per-port page mapping + runtime settings, stored as
# config.json next to dashboard.py (not committed). /api/config reads and
# writes it, so changes survive reboots and process restarts.
CONFIG_FILE = os.path.join(HERE, "config.json")
DEFAULT_SETTINGS = {
    "scroll_step_s": SCROLL_STEP_S,       # seconds per scroll step
    "saver_on": True,                     # screensaver after each full scroll loop
    "saver_s": SCREENSAVER_S,             # seconds the screensaver stays up
    "fetch_pve": FETCH_INTERVALS["pve"],  # data refresh intervals
    "fetch_sonarr": FETCH_INTERVALS["sonarr"],
    "fetch_radarr": FETCH_INTERVALS["radarr"],
}


def _load_config():
    screens_map, settings, saver_map = {}, dict(DEFAULT_SETTINGS), {}
    try:
        with open(CONFIG_FILE) as fh:
            saved = json.load(fh)
        for k, v in (saved.get("screens") or {}).items():
            try:
                port = int(k)
            except (TypeError, ValueError):
                continue
            if port in (1, 2, 3) and (v in BUILDERS or v in ("off", "saver")):
                screens_map[port] = v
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
            if port in (1, 2, 3) and v in SAVER_STYLES:
                saver_map[port] = v
    except Exception:
        pass
    for p in (1, 2, 3):
        screens_map.setdefault(p, "pve")
    return screens_map, settings, saver_map


SAVER_STYLES = ("tree", "jiggle", "none")  # screensaver styles, per-display

config_map, settings, saver_map = _load_config()


def _save_config():
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({
                "screens": {str(k): v for k, v in config_map.items()},
                "settings": settings,
                "savers": {str(k): v for k, v in saver_map.items()},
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
        resp.append({'port': s.port, 'addr': s.addr, 'connected': s.state == 'ok', 'title': s.title})
    return jsonify(resp)

@app.route('/api/config', methods=['GET', 'POST'])
def get_set_config():
    if request.method == 'GET':
        return jsonify({
            "screens": {str(k): v for k, v in config_map.items()},
            "savers": {str(k): v for k, v in saver_map.items()},
            "settings": settings,
        })
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return 'Invalid data', 400
    # Accept either {"screens": {...}, "settings": {...}} or a legacy flat
    # {"1": "pve", "2": "off", ...} mapping.
    screens_in = data.get("screens") if isinstance(data.get("screens"), dict) else data
    settings_in = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    savers_in = data.get("savers") if isinstance(data.get("savers"), dict) else {}
    for k, v in screens_in.items():
        try:
            port = int(k)
            if port not in (1, 2, 3):
                return f'Unknown port {port}', 400
            if v not in BUILDERS and v not in ("off", "saver"):
                return f'Invalid output {v}', 400
            config_map[port] = v
        except (TypeError, ValueError):
            return f'Invalid port {k}', 400
    for k, v in savers_in.items():
        try:
            port = int(k)
            if port not in (1, 2, 3) or v not in SAVER_STYLES:
                return f'Invalid saver for display {k}', 400
            saver_map[port] = v
        except (TypeError, ValueError):
            return f'Invalid saver port {k}', 400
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
        "settings": settings,
    })
screens = []


def make_screens():
    screens = []
    for port in (1, 2, 3):
        env_port = os.environ.get(f"PORT{port}_ADDR") or CFG.get(f"PORT{port}_ADDR")
        addr = int(env_port, 16) if env_port else ADDR_DEFAULT
        screens.append(Screen(port, addr, ""))
    return screens


def main():
    global screens
    screens = make_screens()
    data = {}
    for name, (_, placeholders) in BUILDERS.items():
        data[name] = {"lines": list(placeholders), "ts": 0.0}
    offset = 0
    last_tick = time.time()

    log(f"dashboard starting: font={FONT_NAME}@{FONT_SIZE} pitch={PITCH} rows={SCROLL_ROWS}, screens={[config_map.get(s.port, 'pve') for s in screens]}")
    while True:
        now = time.time()
        # fetch (staggered); config_map read live so /api/config remaps apply
        active = {config_map.get(s.port, "pve") for s in screens}
        for name in active:
            if name not in BUILDERS:
                continue  # "off" / "saver" pages fetch nothing
            fn, _ = BUILDERS[name]
            if now - data[name]["ts"] >= settings[f"fetch_{name}"]:
                try:
                    data[name]["lines"] = fn()
                    data[name]["ts"] = now
                except Exception as e:
                    log(f"{name} fetch error: {type(e).__name__}: {e}")
        # scroll tick
        if now - last_tick >= settings["scroll_step_s"]:
            offset += 1
            last_tick = now
        # render / retry connections
        for s in screens:
            if s.state != "ok":
                if now >= s.next_connect:
                    s.next_connect = now + 60
                    s.connect()
            output = config_map.get(s.port, "pve")
            s.off = output == "off"
            s.saver_force = output == "saver"  # "saver" page: saver is the content
            s.saver_style = saver_map.get(s.port, "none")
            s.title = TITLES.get(output, "")
            s.subtitle = SUBTITLES.get(output, "")
            s.lines = data[output]["lines"] if output in BUILDERS else []
            s.render(offset)
        time.sleep(0.1)  # render tick: 10 fps so the savers animate


def test_pattern(display):
    """Draw a verification pattern: full white frame, then a border + all
    8 text pages. Leaves readable text on screen. With the WRONG driver
    class (e.g. ssd1306 on an SH1106 chip) the text renders shifted/garbled."""
    from luma.core.render import canvas
    with canvas(display) as drv:
        drv.rectangle((0, 0, WIDTH - 1, HEIGHT - 1), fill="white")
    time.sleep(1)
    with canvas(display) as drv:
        drv.line([(0, 0), (WIDTH - 1, 0)], fill="white")
        drv.line([(0, HEIGHT - 1), (WIDTH - 1, HEIGHT - 1)], fill="white")
        drv.line([(0, 0), (0, HEIGHT - 1)], fill="white")
        drv.line([(WIDTH - 1, 0), (WIDTH - 1, HEIGHT - 1)], fill="white")
        for page in range(8):
            drv.text((4, page * 8), f"p{page} ABCdef 0123", font=FONT, fill="white")


def test_mode():
    for port in (1, 2, 3):
        env_port = os.environ.get(f"PORT{port}_ADDR") or CFG.get(f"PORT{port}_ADDR")
        addr = int(env_port, 16) if env_port else ADDR_DEFAULT
        screen = Screen(port, addr, "TEST")
        if screen.connect():
            test_pattern(screen.display)
            log(f"i2c-{port}: display OK with driver {DRIVER}")
        else:
            log(f"i2c-{port}: no display at 0x{addr:02X}")
    log(f"done - if a pattern looked shifted/garbled, try the other driver: OLED_DRIVER=ssd1306")


if __name__ == "__main__":
    if "--test" in sys.argv:
        test_mode()
    else:
        # start API server in background thread
        threading.Thread(target=app.run, kwargs={'host': '0.0.0.0', 'port': 8000}, daemon=True).start()
        main()
