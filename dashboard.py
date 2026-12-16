#!/usr/bin/env python3
"""3x SH1106 I2C (128x64) dashboard for Raspberry Pi 5.

Display 1 (i2c-1): Proxmox nodes + guests
Display 2 (i2c-2): Sonarr recent episode imports
Display 3 (i2c-3): Radarr recent movie imports

Each screen: static header (2 rows) + scrolling region (6 rows), font_8x8 (16 cols x 8 rows).
Missing displays are skipped and retried automatically. Run as a systemd service.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.environ.get("DASH_ENV", os.path.join(HERE, ".env"))
FONT = os.environ.get("DASH_FONT", "font_8x8.bdf")
ADDR_DEFAULT = int(os.environ.get("DASH_ADDR", "0x3C"), 16)
COLS, ROWS = 16, 8
HEADER_ROWS, SCROLL_ROWS = 2, 6
SCROLL_STEP_S = 2.5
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
        lines.append(f"CT:{len(lxc)} VM:{len(qemu)} UP:{up}")
        for g in sorted(lxc + qemu, key=lambda g: g["vmid"]):
            st = "U" if g.get("status") in ("running", "paused") else "O"
            lines.append(f" {st} {g['vmid']} {fit(g.get('name', ''), 8)}")
    return lines or ["Proxmox:", "no nodes online"]


def _recent(history_url, key, id_field, id_map, extra_getter, event_types):
    """Build 2-row-per-item lines from /history import/grab events."""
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
        lines.append(fit(title))
        lines.append(fit(q or f"{dt:%m-%d %H:%M}", COLS))
    return lines or ["no recent imports"]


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
        self.display = None
        self.state = "pending"  # pending | ok | down

    def connect(self):
        if self.display is not None:
            return True
        try:
            from luma.core.serial import i2c
            from luma.oled.display import SH1106
            serial = i2c(port=self.port, address=self.addr)
            display = SH1106(serial)
            # blank frame to confirm the device answers
            from luma.core.render import canvas
            with canvas(display) as drv:
                drv.text((0, 0), " " * COLS, font=FONT)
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
        visible = []
        if self.lines:
            step = offset % (len(self.lines) + SCROLL_PAUSE_ROWS)
            visible = self.lines[step : step + SCROLL_ROWS]
        else:
            visible = []
        pad = [""] * (SCROLL_ROWS - len(visible))
        with canvas(self.display) as drv:
            drv.text((0, 0), fit(self.title, COLS), font=FONT)
            drv.text((0, 8), fit(self.subtitle, COLS), font=FONT)
            for i, ln in enumerate(visible + pad):
                drv.text((0, 16 + i * 8), ln, font=FONT)
        self.display.update()


SCROLL_PAUSE_ROWS = 2  # blank lines between wrap loops
SUBTITLES = {"Proxmox:": "nodes & guests", "Sonarr TV:": "episode imports", "Radarr:": "movie imports"}


def make_screens():
    screens = []
    for port in (1, 2, 3):
        env_port = os.environ.get(f"PORT{port}_ADDR")
        addr = int(env_port, 16) if env_port else ADDR_DEFAULT
        title = ("PROXMOX", "SONARR TV", "RADARR")[port - 1]
        screens.append(Screen(port, addr, title))
    return screens


def main():
    screens = make_screens()
    data = {}
    for name in BUILDERS:
        data[name] = {"lines": list(BUILDERS[name][1]), "ts": 0.0}
    data_by_screen = {0: "pve", 1: "sonarr", 2: "radarr"}
    offset = 0
    last_tick = time.time()

    log(f"dashboard starting: fonts={FONT}, screens={[s.title for s in screens]}")
    while True:
        now = time.time()
        # fetch (staggered)
        for s_i, s in enumerate(screens):
            name = data_by_screen[s_i]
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
        for s_i, s in enumerate(screens):
            if s.state != "ok":
                if int(now) % 60 == 0:
                    s.connect()
            s.subtitle = SUBTITLES.get(s.title, "")
            lines = data[data_by_screen[s_i]]["lines"]
            s.lines = lines
            s.render(offset)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
