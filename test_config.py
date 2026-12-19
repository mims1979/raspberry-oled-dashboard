import sys, types, os
d = sys.argv[1] if len(sys.argv) > 1 else '/home/mims1979/raspberry-oled-dashboard'
sys.path.insert(0, d)
for name in ('luma', 'luma.oled', 'luma.core', 'luma.core.render', 'luma.core.serial', 'luma.core.device'):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules['luma.core.render'].canvas = None
sys.modules['luma.core.serial'].i2c = types.ModuleType('i2c')
os.chdir(d)

import importlib
dash = importlib.import_module('dashboard')
print('import ok; font:', dash.FONT, 'size:', dash.FONT_SIZE, 'pitch:', dash.PITCH, 'rows:', dash.SCROLL_ROWS, 'cols:', dash.COLS, 'arrow_w:', dash.ARROW_W)

f = dash.fit
a = f('guest 901 with a fairly long name for the cluster')
print('fit:', repr(a), dash.FONT.getlength(a), '<= 126')
print('fit2:', repr(f('proxmox: 2 nodes up, 12 guests total, cpu avg 12%, load 0.35')))
print('fit3:', repr(f('CT:3 VM:1 UP:45d')))
print('arrow:', repr(dash.arrow_line(dash.ARROW_UP, '104 my-very-long-guest-name-here-for-testing')))

p = dash._episode_parts('The.Expanse.S06E09.WEBRip.1080p.mkv')
print('ep:', p)
print('ep2:', dash._episode_parts('Severance.U.S01E04.Remastered.2160p.WEB-DL.DDP5.1.x265.mkv'))
print('movie:', dash._clean_movie('Proxies.2026.1080p.WEBRip.mkv'))
print('movie2:', dash._clean_movie('Dune.Part.2.2024.2160p.WEB-DL.HDR10.x265-Remux.mkv'))

# config persistence round-trip. The test mutates the live config.json, so
# snapshot the production file first and restore it byte-for-byte at the end.
import json as _json
_orig_raw = None
if os.path.exists(dash.CONFIG_FILE):
    _orig_raw = open(dash.CONFIG_FILE).read()
os.remove(dash.CONFIG_FILE)
dash.config_map = {1: "sonarr", 2: "sonarr", 3: "saver"}  # stacked + saver-only
dash.saver_map = {3: "jiggle"}  # isolate from production saver state
dash.settings["saver_on"] = False
dash.settings["saver_s"] = 60.0
dash.settings["scroll_speed"] = 0.4
dash._save_config()
raw = open(dash.CONFIG_FILE).read()
print('config.json:', raw)
assert '"saver_on": false' in raw
assert '"savers"' in raw and '"3": "jiggle"' in raw

# reload simulation: new load
import json
sc, st, sv, sm = dash._load_config()
assert sc == {1: "sonarr", 2: "sonarr", 3: "saver", 4: "off"}, sc
assert sv == {3: "jiggle"}, sv
assert st["saver_on"] is False and st["saver_s"] == 60.0 and st["scroll_speed"] == 0.4, st
assert sm == {1: "sh1106-128x64", 2: "sh1106-128x64", 3: "sh1106-128x64", 4: "ssd1306-128x64"}, sm
print('config round-trip ok')

# API handlers via test client
with dash.app.test_request_context('/api/config', method='POST', json={"screens": {"1": "radarr", "3": "pve"}, "settings": {"saver_on": True, "fetch_pve": 10}}):
    r = dash.get_set_config()
    body = r.get_json()
print('api post:', body)
assert body["screens"] == {"1": "radarr", "2": "sonarr", "3": "pve"}
assert body["settings"]["saver_on"] is True and body["settings"]["fetch_pve"] == 10.0
with dash.app.test_request_context('/api/config', method='GET'):
    r2 = dash.get_set_config()
print('api get ok:', r2.get_json()["screens"])
# legacy flat mapping still works
with dash.app.test_request_context('/api/config', method='POST', json={"1": "off"}):
    r3 = dash.get_set_config()
assert r3.get_json()["screens"]["1"] == "off"
# saver-only display + per-display saver style
with dash.app.test_request_context('/api/config', method='POST', json={"screens": {"2": "saver"}, "savers": {"2": "jiggle"}}):
    r4 = dash.get_set_config()
assert r4.get_json()["screens"]["2"] == "saver"
assert r4.get_json()["savers"]["2"] == "jiggle"
# invalid saver style rejected (raw handler returns a (msg, status) tuple)
with dash.app.test_request_context('/api/config', method='POST', json={"savers": {"1": "nope"}}):
    r5 = dash.get_set_config()
assert r5[1] == 400, r5
# display model selection
with dash.app.test_request_context('/api/config', method='POST', json={"models": {"4": "ssd1306-128x64"}}):
    r6 = dash.get_set_config()
assert r6.get_json()["models"]["4"] == "ssd1306-128x64", r6
# invalid model rejected
with dash.app.test_request_context('/api/config', method='POST', json={"models": {"4": "nope"}}):
    r7 = dash.get_set_config()
assert r7[1] == 400, r7

# restore the production config byte-for-byte (test mutated the live file)
if _orig_raw is None:
    dash.config_map = {1: "pve", 2: "sonarr", 3: "radarr"}
    dash.saver_map = {}
    dash.settings = dict(dash.DEFAULT_SETTINGS)
    dash._save_config()
else:
    with open(dash.CONFIG_FILE, "w") as fh:
        fh.write(_orig_raw)
print('restored config:', open(dash.CONFIG_FILE).read())
print('ALL TESTS PASS')
