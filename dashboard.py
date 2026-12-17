#!/usr/bin/env python3
"""3x SH1106 I2C (128x64) dashboard for Raspberry Pi 5.

Display 1 (i2c-1): Proxmox nodes + guests
Display 2 (i2c-2): Sonarr recent episode imports
Display 3 (i2c-3): Radarr recent movie imports

Each screen: static header (2 rows) + scrolling region (5 rows) + bottom ticker
(1 row), font_8x8 (16 cols x 8 rows). The ticker scrolls horizontally at
~2 px/s with per-screen text (node uptime summary / latest imports).
Missing displays are skipped and retried automatically. Run as a systemd service.

Driver: these 1.3" 128x64 modules are SH1106 controllers (NOT SSD1306 — SSD1306
driver code renders shifted/garbage on them). Driver is selectable via the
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
    FONT = ImageFont.load_default()
except Exception:
    FONT = None
ADDR_DEFAULT = int(os.environ.get("DASH_ADDR", "0x3C"), 16)
COLS, ROWS = 16, 8
HEADER_ROWS, SCROLL_ROWS, TICKER_ROWS = 2, 5, 1
SCROLL_STEP_S = 2.5
TICKER_STEP_PX = 1  # px per render tick (~2 px/s)
TICKER_GAP = 4  # spaces between ticker wrap loops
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


def build_pve_lines():
    lines, ticker = [], []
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
        lines.append(f"CT:{len(lxc)} VM:{len(qemu)} UP:{up}")
        for g in sorted(lxc + qemu, key=lambda g: g["vmid"]):
            st = "U" if g.get("status") in ("running", "paused") else "O"
            lines.append(f" {st} {g['vmid']} {fit(g.get('name', ''), 8)}")
        ticker.append(f"{name} CT:{len(lxc)} VM:{len(qemu)} UP:{up}")
    if not lines:
        lines = ["Proxmox:", "no nodes online"]
    return lines, "   ".join(ticker) or "no nodes online"


def _recent(history_url, key, id_field, id_map, extra_getter, event_types):
    """Build (lines, ticker) from /history import/grab events."""
    recs = http_json(history_url + "/api/v3/history?limit=40", key)["records"]
    lines, seen = [], set()
    ticker = []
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
        lines.append(fit(title))
        lines.append(fit(q or f"{dt:%m-%d %H:%M}", COLS))
        ticker.append(f"{title} {q}".strip())
    if not lines:
        lines = ["no recent imports"]
    return lines, "   ".join(ticker) or "no recent imports"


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
        self.ticker_text = ""
        self.ticker_x = 0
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

    def render(self, offset):
        if self.state != "ok" or self.display is None:
            return
        from luma.core.render import canvas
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
                W, H = COLS * 8, ROWS * 8
                self.snow = [[random.randrange(W), random.randrange(H),
                               10 + random.random() * 12] for _ in range(36)]
            self._last_step = step
            visible = self.lines[step : step + SCROLL_ROWS]
        pad = [""] * (SCROLL_ROWS - len(visible))
        # ticker: horizontal scroll on the bottom row (~2 px/s)
        text = (self.ticker_text or "").strip()
        w = (len(text) + TICKER_GAP) * 8
        if w:
            self.ticker_x = (self.ticker_x + TICKER_STEP_PX) % w
        with canvas(self.display) as drv:
            drv.text((0, 0), fit(self.title, COLS), font=FONT, fill="white")
            drv.text((0, 8), fit(self.subtitle, COLS), font=FONT, fill="white")
            for i, ln in enumerate(visible + pad):
                drv.text((0, 16 + i * 8), ln, font=FONT, fill="white")
            y_ticker = (HEADER_ROWS + SCROLL_ROWS) * 8
            if w:
                for dx in (-self.ticker_x, -self.ticker_x + w):
                    if dx < COLS * 8 and dx + len(text) * 8 > 0:
                        drv.text((dx, y_ticker), text, font=FONT, fill="white")

    def _render_saver(self):
        """Christmas tree + falling snow, shown for SCREENSAVER_S after each
        scroll-loop wrap. Tree is solid horizontal lines (cheap, no polygon
        reliance); snowflakes are 2x2 flakes that wrap to the top."""
        from luma.core.render import canvas
        W, H = COLS * 8, ROWS * 8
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


SUBTITLES = {"Proxmox:": "nodes & guests", "Sonarr TV:": "episode imports", "Radarr:": "movie imports"}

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
            if v not in BUILDERS:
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
    # Assign titles per current config mapping
    for s in screens:
        output = config_map.get(s.port, 'pve')
        s.title = SUBTITLES.get(output, output)
    # Data per screen mapping index -> output key
    data_by_screen = {i: config_map.get(s.port, 'pve') for i, s in enumerate(screens)}
    data = {}
    for name in BUILDERS:
        data[name] = {"lines": list(BUILDERS[name][1]), "ticker": "", "ts": 0.0}
    offset = 0
    last_tick = time.time()

    log(f"dashboard starting: font=default, screens={[s.title for s in screens]}")
    while True:
        now = time.time()
        # fetch (staggered)
        for s_i, s in enumerate(screens):
            name = data_by_screen[s_i]
            fn, _ = BUILDERS[name]
            if now - data[name]["ts"] >= FETCH_INTERVALS[name]:
                try:
                    lines, ticker = fn()
                    data[name]["lines"] = lines
                    data[name]["ticker"] = ticker
                    data[name]["ts"] = now
                except Exception as e:
                    log(f"{name} fetch error: {type(e).__name__}: {e}")
        # scroll tick
        if now - last_tick >= SCROLL_STEP_S:
            offset += 1
            last_tick = now
        # render / retry connections
        for s_i, s in enumerate(screens):
            if s.state != "ok":
                if now >= s.next_connect:
                    s.next_connect = now + 60
                    s.connect()
            s.subtitle = SUBTITLES.get(s.title, "")
            d = data[data_by_screen[s_i]]
            s.lines = d["lines"]
            s.ticker_text = d["ticker"]
            s.render(offset)
        time.sleep(0.5)


def test_pattern(display):
    """Draw a verification pattern: full white frame, then a border + all
    8 text pages. Leaves readable text on screen. With the WRONG driver
    class (e.g. ssd1306 on an SH1106 chip) the text renders shifted/garbled."""
    from luma.core.render import canvas
    with canvas(display) as drv:
        drv.rectangle((0, 0, COLS * 8 - 1, ROWS * 8 - 1), fill="white")
    time.sleep(1)
    with canvas(display) as drv:
        drv.line([(0, 0), (COLS * 8 - 1, 0)], fill="white")
        drv.line([(0, ROWS * 8 - 1), (COLS * 8 - 1, ROWS * 8 - 1)], fill="white")
        drv.line([(0, 0), (0, ROWS * 8 - 1)], fill="white")
        drv.line([(COLS * 8 - 1, 0), (COLS * 8 - 1, ROWS * 8 - 1)], fill="white")
        for page in range(ROWS):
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
        threading.Thread(target=app.run, kwargs={'host':'0.0.0.0','port':8000}, daemon=True).start()
        main()
