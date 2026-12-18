"""
Draw the app icons (PNG) from the favicon's shapes, for the installable web app (PWA) and the Android build.

    python scripts/make_icons.py        # writes frontend/public/icons/*.png

frontend/public/favicon.svg is a 32x32 drawing: a paper square, an open ensō circle (radius 10.5, gap on the
right), a short tail and a red dot. Browsers need PNGs at 192 and 512 px to install a web app, Android wants a
"maskable" one whose content sits inside the middle 80% (launchers crop it to a circle or squircle), and
iOS uses a 180 px apple-touch-icon. Pillow only; drawn 4x larger and scaled down for smooth edges.
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "frontend" / "public" / "icons"
PAPER, INK, DOT = (244, 239, 228, 255), (38, 35, 31, 255), (181, 67, 47, 255)
SS = 4  # supersampling


def draw(size: int, *, maskable: bool = False) -> Image.Image:
    big = size * SS
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if maskable:
        d.rectangle([0, 0, big, big], fill=PAPER)  # full bleed: the launcher cuts the shape
        scale, offset = big * 0.8 / 32, big * 0.1  # the drawing inside the safe middle 80%
    else:
        d.rounded_rectangle([0, 0, big - 1, big - 1], radius=big * 8 / 32, fill=PAPER)
        scale, offset = big / 32, 0.0

    def p(x: float, y: float) -> tuple[float, float]:
        return offset + x * scale, offset + y * scale

    # The ensō: SVG arc from (25.6, 11.2) to (24.4, 23), r 10.5, large arc, sweep 0 -> centre (16.38, 16.22),
    # drawn from 40.2° round to 331.4° (the gap is on the right).
    cx, cy, r = 16.38, 16.22, 10.5
    width = 2.6 * scale
    half = 2.6 / 2  # Pillow's arc grows inward from its box: widen the box so the stroke centres on r
    x0, y0 = p(cx - r - half, cy - r - half)
    x1, y1 = p(cx + r + half, cy + r + half)
    d.arc([x0, y0, x1, y1], start=40.2, end=331.4, fill=INK, width=round(width))
    for angle in (40.2, 331.4):  # round line caps
        ex, ey = p(cx + r * math.cos(math.radians(angle)), cy + r * math.sin(math.radians(angle)))
        d.ellipse([ex - width / 2, ey - width / 2, ex + width / 2, ey + width / 2], fill=INK)
    # The tail: SVG "M24.4 23 c1 -1.7 1.6 -3.5 1.6 -5.4", width 1.3, opacity .55. Drawing on RGBA replaces pixels
    # instead of blending, so the 55% ink is mixed with the paper up front.
    p0, p1, p2, p3 = (24.4, 23.0), (25.4, 21.3), (26.0, 19.5), (26.0, 17.6)
    tail = []
    for i in range(25):
        t = i / 24
        a, b, c, e = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3
        tail.append(p(a * p0[0] + b * p1[0] + c * p2[0] + e * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + e * p3[1]))
    soft = tuple(round(0.55 * i + 0.45 * pa) for i, pa in zip(INK[:3], PAPER[:3], strict=True)) + (255,)
    tail_w = 1.3 * scale
    d.line(tail, fill=soft, width=round(tail_w), joint="curve")
    tx, ty = tail[-1]
    d.ellipse([tx - tail_w / 2, ty - tail_w / 2, tx + tail_w / 2, ty + tail_w / 2], fill=soft)
    # The red dot.
    dx, dy = p(16, 16.5)
    dr = 2.2 * scale
    d.ellipse([dx - dr, dy - dr, dx + dr, dy + dr], fill=DOT)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    targets = {"icon-192.png": (192, False), "icon-512.png": (512, False),
               "icon-maskable-512.png": (512, True), "apple-touch-icon.png": (180, True)}
    for name, (size, maskable) in targets.items():
        draw(size, maskable=maskable).save(OUT / name, optimize=True)
        print(f"wrote {OUT / name}")


if __name__ == "__main__":
    main()
