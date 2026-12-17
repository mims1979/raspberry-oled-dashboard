"""Parse X11 BDF font_8x8.bdf and build a luma.core.bitmap_font for luma.oled 3.x."""
import sys
from PIL import Image
from luma.core import bitmap_font as bf

bdf = open("/tmp/font_8x8.bdf", "rb").read().decode("latin-1")

glyphs = {}  # encoding -> list of row-bytes
cur = None
rows = None
for line in bdf.splitlines():
    line = line.rstrip("\n")
    if line.startswith("ENCODING"):
        cur = int(line.split()[1])
    elif line == "BITMAP":
        rows = []
    elif line.startswith("ENDCHAR"):
        if cur is not None and rows is not None:
            glyphs[cur] = rows
        cur = None
        rows = None
    elif rows is not None and cur is not None:
        if line and len(line) == 2:
            rows.append(int(line, 16))

idx = sorted(c for c in glyphs if 32 <= c <= 126)
assert len(idx) == 95, f"expected 95 glyphs, got {len(idx)}"

CELL, TABLE_ROWS = 8, 1
cols = len(idx)
img = Image.new("1", (cols * CELL, CELL), 0)
px = img.load()
for i, c in enumerate(idx):
    for y in range(8):
        byte = glyphs[c][y] if y < len(glyphs[c]) else 0
        for x in range(8):
            if byte & (0x80 >> x):
                px[i * CELL + x, y] = 1

font = bf.bitmap_font()
font.load_sprite_table(img, index=idx, xwidth=8, glyph_size=(8, 8), cell_size=(8, 8))
out = sys.argv[1]
font.save(out)

# roundtrip check
loaded = bf.load(out)
assert hasattr(loaded, "getmask"), "loaded font missing getmask"
print("OK saved", out, "glyphs:", len(idx))
