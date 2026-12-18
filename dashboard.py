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
import os
import random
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
ARROW_COLS = max(6, (WIDTH - 10) // FONT_SIZE)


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


def fit(s, n=COLS):
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "."


ARROW_UP = "\u25b2"    # filled triangle, points up
ARROW_DOWN = "▼"  # filled triangle, points down


def arrow_line(marker, text):
    """Line prefixed with a status marker. The renderer strips the marker
    and draws the triangle itself (crisp at any size, no glyph needed in
    the font), then draws the remaining text after the arrow column."""
    return marker + fit(text, ARROW_COLS)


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
            lines.append(arrow_line(m, f"{g['vmid']} {fit(g.get('name', ''), 8)}"))
    if not lines:
        lines = ["Proxmox:", "no nodes online"]
    return lines


def _recent(history_url, key, id_field, id_map, extra_getter, event_types):
    """Build scroll lines from /history import/grab events."""
    recs = http_json(history_url + "/api/v3/history?limit=40", key)["records"]
    lines, seen = [], set()
    for h in recs:
        if h.get("eventType") not in event_types:
            continue
        rid = h.get(id_field)
        if rid in seen:
            continue
        seen.add(rid)
        title = id_map.get(rid, f"#{rid}")
        dt = datetime.fromisoformat(h["date"].replace("Z", "+00:00")).astimezone(timezone.utc)
        q = extra_getter(h)
        lines.append(arrow_line(ARROW_UP, title))
        lines.append(fit(q or f"{dt:%m-%d %H:%M}", COLS))
    if not lines:
        lines = ["no recent imports"]
    return lines


def build_sonarr_lines():
    series = http_json(CFG["SONARR_URL"] + "/api/v3/series", CFG["SONARR_API_KEY"])
    id_map = {s["id"]: s["title"] for s in series}
    return _recent(
        CFG["SONARR_URL"], CFG["SONARR_API_KEY"], "seriesId", id_map,
        lambda h: h.get("quality", {}).get("quality", {}).get("name", ""),
        {"episodeImported", "grabbed"},
    )


def build_radarr_lines():
    movies = http_json(CFG["RADARR_URL"] + "/api/v3/movie", CFG["RADARR_API_KEY"])
    id_map = {m["id"]: m["title"] for m in movies}
    return _recent(
        CFG["RADARR_URL"], CFG["RADARR_API_KEY"], "movieId", id_map,
        lambda h: h.get("quality", {}).get("quality", {}).get("name", ""),
        {"movieImported", "downloadFolderImported", "grabbed"},
    )


BUILDERS = {
    "pve": (build_pve_lines, ["Proxmox:", "waiting..."]),
    "sonarr": (build_sonarr_lines, ["Sonarr TV:", "waiting..."]),
    "radarr": (build_radarr_lines, ["Radarr:", "waiting..."]),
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
        self.snow = None
        self._last_step = None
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
        if self.state != "ok" or self.display is None:
            return
        from luma.core.render import canvas
        if self.off:
            # power dot: one lit px so a disabled page visibly has power
            with canvas(self.display) as drv:
                drv.rectangle((0, 0, 0, 0), fill="white")
            return
        now = time.time()
        if now < self.saver_until:
            self._render_saver()
            return
        visible = []
        if self.lines:
            step = offset % (len(self.lines) + SCROLL_PAUSE_ROWS)
            # wrap of the scroll loop -> screensaver for SCREENSAVER_S
            if self._last_step is not None and self._last_step != 0 and step == 0:
                self.saver_until = now + SCREENSAVER_S
                W, H = WIDTH, HEIGHT
                self.snow = [[random.randrange(W), random.randrange(H),
                               10 + random.random() * 12] for _ in range(36)]
            self._last_step = step
            visible = self.lines[step : step + SCROLL_ROWS]
        pad = [""] * (SCROLL_ROWS - len(visible))
        scroll_y = HEADER_ROWS * PITCH
        with canvas(self.display) as drv:
            drv.text((0, 0), fit(self.title, COLS), font=FONT_BOLD, fill="white")
            drv.text((0, PITCH), fit(self.subtitle, COLS), font=FONT, fill="white")
            for i, ln in enumerate(visible + pad):
                y = scroll_y + i * PITCH
                if ln[:1] in (ARROW_UP, ARROW_DOWN):
                    self._draw_arrow(drv, ln[:1] == ARROW_UP, y)
                    drv.text((10, y), ln[1:], font=FONT, fill="white")
                elif ln:
                    drv.text((0, y), ln, font=FONT, fill="white")

    def _render_saver(self):
        """Christmas tree + falling snow, shown for SCREENSAVER_S after each
        scroll-loop wrap. Tree is solid horizontal lines (cheap, no polygon
        reliance); snowflakes are 2x2 flakes that wrap to the top."""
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
            for fl in self.snow:  # flake = [x, y, px/s]
                fl[1] += fl[2] * 0.5
                if fl[1] >= H:
                    fl[1] -= H
                    fl[0] = random.randrange(W)
                x, y = int(fl[0]), int(fl[1])
                drv.rectangle((x, y, x + 1, y + 1), fill="white")


TITLES = {"pve": "Proxmox:", "sonarr": "Sonarr TV:", "radarr": "Radarr:", "off": ""}
SUBTITLES = {"pve": "nodes & guests", "sonarr": "episode imports", "radarr": "movie imports", "off": ""}

config_map = {1: "pve", 2: "sonarr", 3: "radarr"}

config_map = {1: "pve", 2: "sonarr", 3: "radarr"}

@app.route('/api/screens')
def get_screens():
    resp = []
    for s in screens:
        resp.append({'port': s.port, 'addr': s.addr, 'connected': s.state == 'ok', 'title': s.title})
    return jsonify(resp)

@app.route('/api/config', methods=['GET', 'POST'])
def get_set_config():
    if request.method == 'GET':
        return jsonify(config_map)
    data = request.get_json()
    if not isinstance(data, dict):
        return 'Invalid data', 400
    for k, v in data.items():
        try:
            port = int(k)
            if port not in [s.port for s in screens]:
                return f'Unknown port {port}', 400
            if v not in BUILDERS and v != "off":
                return f'Invalid output {v}', 400
            config_map[port] = v
        except Exception as e:
            return str(e), 400
    return jsonify(config_map)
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
            if name == "off":
                continue
            fn, _ = BUILDERS[name]
            if now - data[name]["ts"] >= FETCH_INTERVALS[name]:
                try:
                    data[name]["lines"] = fn()
                    data[name]["ts"] = now
                except Exception as e:
                    log(f"{name} fetch error: {type(e).__name__}: {e}")
        # scroll tick
        if now - last_tick >= SCROLL_STEP_S:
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
            s.title = TITLES.get(output, "")
            s.subtitle = SUBTITLES.get(output, "")
            s.lines = data[output]["lines"] if output != "off" else []
            s.render(offset)
        time.sleep(0.5)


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
