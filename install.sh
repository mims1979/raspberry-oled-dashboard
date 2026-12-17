#!/bin/sh
# One-shot install for Raspberry Pi OS (trixie), Pi 5. Run as the mims1979 user (sudo required).
set -e
sudo apt update
sudo apt install -y i2c-tools python3-venv python3-pip
DIR=/home/mims1979/raspberry-oled-dashboard
mkdir -p "$DIR"
cp dashboard.py "$DIR/"
cp .env.example "$DIR/.env.example"
if [ -f "$DIR/.env" ]; then
  echo "Found existing $DIR/.env"
else
  cp .env.example "$DIR/.env"
  echo "EDIT $DIR/.env with your keys!"
fi
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install luma.oled
# enable i2c-2 and i2c-3 (RP1) if not already present
sudo bash -c 'for o in i2c2-pi5 i2c3-pi5; do
  grep -q "^dtoverlay=$o" /boot/firmware/config.txt || echo "dtoverlay=$o" | sudo tee -a /boot/firmware/config.txt >/dev/null
done'
cp oled-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable oled-dashboard
echo "Installed. Reboot once to activate i2c2/i2c3, then: sudo systemctl start oled-dashboard"
