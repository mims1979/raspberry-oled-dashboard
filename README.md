# 3x SH1106 OLED Dashboard for Raspberry Pi 5

Three 1.3" SH1106 I2C displays (128x64), each on its own native Pi 5 I2C bus — no multiplexer.

| Display | Bus | GPIO / header pin | Default content |
|---|---|---|---|
| 1 | `i2c-1` | SCL pin 5 (GPIO3) / SDA pin 3 (GPIO2) | Proxmox nodes + CT/VMs |
| 2 | `i2c-2` | SCL pin 8 (GPIO5) / SDA pin 7 (GPIO4) | Sonarr recent episode imports |
| 3 | `i2c-3` | SCL pin 10 (GPIO7) / SDA pin 9 (GPIO6) | Radarr recent movie imports |

All GND and VCC pins are tied to the shared breadboard rails (GND / 3.3 V).

![wiring](docs/wiring-schematic.svg)

## Wiring (per module, 4-pin header)

| OLED pin | → Pi header |
|---|---|
| GND | 6 (shared rail) |
| VCC | 1 (3.3 V, shared rail) |
| SCL | 5 / 8 / 10 |
| SDA | 3 / 7 / 9 |

> **VCC is 3.3 V, not 5 V — use pin 1, not pin 2.** These SH1106 modules
> are 3.3 V devices; one was fried (burn smell) when VCC landed on the
> 5 V rail.

No level shifter needed: at 3.3 V both the Pi GPIO and the module run
the same 3.3 V logic level.

## Fresh image setup

A fresh Raspberry Pi OS (trixie) image logs in as `pi` (password `raspberry`) with
i2c-1 already enabled. Before running install.sh, create the user the service runs as:

```sh
sudo adduser mims1979          # add to sudo group
sudo cp /home/pi/.ssh/authorized_keys /home/mims1979/.ssh/  # keep key login
```

If i2c-1 was not enabled by the image: `sudo raspi-config` → Enable I2C → reboot.
install.sh idempotently adds the `i2c2-pi5` / `i2c3-pi5` overlays for the other two buses.

## Install (Raspberry Pi OS trixie, Pi 5)

```sh
sudo apt update
sudo apt install -y i2c-tools python3-venv python3-pip
python3 -m venv /home/mims1979/raspberry-oled-dashboard/venv
/home/mims1979/raspberry-oled-dashboard/venv/bin/pip install flask luma.oled
# copy dashboard.py, web.html, docs.html, .env (from .env.example) into the project dir
cp oled-dashboard.service /etc/systemd/system/ && sudo systemctl enable --now oled-dashboard
```

Check logs: `sudo journalctl -u oled-dashboard -f`
Verify devices: `i2cdetect -y 1`, `i2cdetect -y 2`, `i2cdetect -y 3` (expect 0x3C per bus)

## Configuration

Two config surfaces, deliberately split:

### `.env` — credentials + hardware (restart required to apply)

Never committed — see `.env.example`:

```
PVE_URL=https://192.168.0.5:8006
PVE_TOKEN=uid@pve!token
SONARR_URL=http://192.168.0.183:8787
SONARR_API_KEY=...
RADARR_URL=http://192.168.0.183:7878
RADARR_API_KEY=...
OLED_DRIVER=sh1106       # or ssd1306 (see below)
OLED_CONTRAST=255        # 0-255
```

Optional: `PORT1_ADDR` / `PORT2_ADDR` / `PORT3_ADDR` (hex I2C address, default `0x3C`),
`DASH_FONT` (default `fonts/DejaVuSans.ttf`), `DASH_FONT_SIZE` (default 8 px — larger
font automatically yields fewer visible rows), `DASH_ENV` (path to .env).

### `config.json` — everything else (live, persisted automatically)

```json
{
  "screens":  {"1": "pve", "2": "sonarr", "3": "radarr"},
  "savers":   {"3": "jiggle"},
  "settings": {
    "scroll_speed": 1.0,
    "loop_speed": 12,
    "saver_on": true,
    "saver_s": 60,
    "fetch_pve": 60,
    "fetch_sonarr": 300,
    "fetch_radarr": 300
  }
}
```

- **`screens`** — page per display. A page can be assigned to multiple displays.
  Pages: `pve`, `sonarr`, `radarr`, `off` (blank + power dot), `saver` (screensaver only).
- **`savers`** — saver style per display: `tree` (christmas tree + snow, default),
  `jiggle`, or `full` (every pixel lit — calibration pattern).
- **`settings`** — `scroll_speed` lines/second for the continuous upward scroll
  (one row at a time, wrapping at the end); `loop_speed` px/second for the
  horizontal loop of over-long titles; `saver_on` enables the screensaver;
  `saver_s` how long the saver runs after a full scroll loop;
  `fetch_*` per-source refresh intervals in seconds.

### Web panel

`http://192.168.0.30:8000/` — per-display page + saver selects, all timing knobs,
live connection dots. Every change POSTs to `/api/config`; no restart.
Docs page: `http://192.168.0.30:8000/docs`.

### API

```
GET  /api/screens   [{port, addr, connected, title}, ...]
GET  /api/config    {screens, savers, settings}
POST /api/config    partial update — any subset of {screens, savers, settings}
```

Example: display 3 → jiggle-only screen.

```sh
curl -X POST http://192.168.0.30:8000/api/config \
  -H 'Content-Type: application/json' \
  -d '{"screens": {"3": "saver"}, "savers": {"3": "jiggle"}}'
```

The legacy flat form `{"3": "saver"}` is accepted as a screens mapping. Invalid
values return HTTP 400.

## Driver selection & hardware test

`pip install luma.oled` gives the 3.x API (imports from `luma.oled.device`); the code
targets that — 2.x does not work.

Some "SH1106" 1.3" modules ship a different driver IC, so the driver is selectable
via `OLED_DRIVER` (or in `.env`). To verify wiring + driver on the bench, without
touching Proxmox/Sonarr/Radarr:

```sh
python3 dashboard.py --test        # draws border, text, full-screen frames
OLED_DRIVER=ssd1306 python3 dashboard.py --test
```

If a test pattern looks shifted, garbled, or half-height, the wrong driver is
selected — try the other one. A blank screen with a good test pattern on another
module means: check VCC (3.3 V!) and the I2C address (`i2cdetect -y 1/2/3`).

## Behavior

- Each screen: 2 static header rows + a scrolling content region; font is a DejaVu
  TTF at `DASH_FONT_SIZE`. Scrolling is continuous line-by-line (pause on wrap),
  then the screensaver takes over for `saver_s` seconds (when `saver_on`).
- Proxmox screen: per node `CT:/VM:/UP:` counts then one row per guest (up/down
  indicators), refresh `fetch_pve`.
- Sonarr screen: newest imports — series, episode number, episode name — from
  `/api/v3/history` (deduped). Radarr screen: newest movie imports (titles).
- A display that's unplugged/missing is retried every minute and never blocks
  the others. A fetch error leaves the last good data on screen and logs the error.
- Savers animate at 10 fps; static content frames are deduped so the I2C bus
  stays quiet when nothing changes.
