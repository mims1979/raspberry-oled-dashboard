# 3x SH1106 OLED Dashboard for Raspberry Pi 5

Three 1.3" SH1106 I2C displays (128x64), each on its own native Pi 5 I2C bus — no multiplexer.

| Display | Bus | GPIO / header pin | Content |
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
# I2C buses 2 and 3 (bus 1 is on by default) — add to /boot/firmware/config.txt
echo "dtoverlay=i2c2-pi5"  >> /boot/firmware/config.txt
echo "dtoverlay=i2c3-pi5"  >> /boot/firmware/config.txt
sudo reboot
sudo apt update
sudo apt install -y i2c-tools python3-venv python3-pip
python3 -m venv /home/mims1979/oled-dashboard/venv
/home/mims1979/oled-dashboard/venv/bin/pip install luma.oled
# copy dashboard.py + .env (from .env.example) into /home/mims1979/oled-dashboard/
cp oled-dashboard.service /etc/systemd/system/ && sudo systemctl enable --now oled-dashboard
```

Check logs: `sudo journalctl -u oled-dashboard -f`
Verify devices: `i2cdetect -y 1`, `i2cdetect -y 2`, `i2cdetect -y 3` (expect 0x3C per bus)

## Configuration

`.env` (never committed — see `.env.example`):

```
PVE_URL=https://192.168.0.5:8006
PVE_TOKEN=uid@pve!token
SONARR_URL=http://192.168.0.183:8787
SONARR_API_KEY=...
RADARR_URL=http://192.168.0.183:7878
RADARR_API_KEY=...
```

Optional overrides: `PORT1_ADDR`, `PORT2_ADDR`, `PORT3_ADDR` (hex, default `0x3C`),
`DASH_FONT` (default `font_8x8.bdf`), `DASH_ENV` (path to .env), and
`OLED_DRIVER` (default `sh1106`, alternative `ssd1306`).

## Driver selection & hardware test

`pip install luma.oled` gives the 3.x API (imports from
`luma.oled.device`); the code targets that — 2.x does not work.

Some "SH1106" 1.3" modules ship a different driver IC, so the driver is
selectable via `OLED_DRIVER` (or in `.env`). To verify wiring + driver on
the bench, without touching Proxmox/Sonarr/Radarr:

```sh
python3 dashboard.py --test        # draws border, text, full-screen frames
OLED_DRIVER=ssd1306 python3 dashboard.py --test
```

If a test pattern looks shifted, garbled, or half-height, the wrong driver
is selected — try the other one. A blank screen with a good test pattern
on another module means: check VCC (3.3 V!) and the I2C address
(`i2cdetect -y 1/2/3`).

## Behavior

- Each screen: 2 static header rows + 5-row scrolling region + a scrolling ticker line at the bottom, font_8x8, 1 row every 2.5 s, pause at wrap. Ticker: Proxmox node summary / newest import titles, scrolls ~2 px/s.
- Proxmox screen: per node `CT:/VM:/UP:` counts then one row per guest (U=up, O=off), refresh 60 s.
- Sonarr/Radarr screens: newest imports/grabs from `/api/v3/history` (deduped), refresh 5 min.
- A display that's unplugged/missing is retried every minute and never blocks the others.
- A fetch error leaves the last good data on screen and logs the error.
