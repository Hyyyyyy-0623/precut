#!/usr/bin/env python3
"""PreCut synthetic demo-media generator (Pillow + numpy + FFmpeg).

This script paints eight short, fully synthetic animated illustrations for the
PreCut storyboard-matching demo.  There is no real footage, stock media, web
request, or generative-image API involved: every frame is drawn procedurally
with Pillow primitives and every soundtrack is synthesized with numpy.  Each
clip carries a small, unobtrusive persistent "SYNTHETIC DEMO" corner label.

Output: eight H.264 / yuv420p MP4 files at 960x540, 24 fps, 8.0 s, with stereo
AAC audio at 48 kHz.  Raw RGB frames are piped directly into FFmpeg; only a
small temporary WAV is written for the synthesised ambient soundtrack.

Example:
    python examples/generate_demo_media.py --out projects/precut-demo/source

FFmpeg is resolved from --ffmpeg, PRECUT_FFMPEG, or PATH.  The default output
folder is examples/demo_source next to this script.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import wave
from pathlib import Path
from typing import Callable, Iterable, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont


# ---------------------------------------------------------------------------
# Output contract / design constants
# ---------------------------------------------------------------------------

W, H = 960, 540
FPS = 24
DURATION = 8.0
NFRAMES = 192
SR = 48000
NSAMP = int(round(DURATION * SR))

# All painting code uses 960x540 design coordinates.  Frames are rasterised at
# 1.5x and Lanczos-downsampled before encoding, which softens Pillow's aliased
# polygon edges without making the renderer slow.
SS = 1.5
WW, HH = int(round(W * SS)), int(round(H * SS))

DEFAULT_OUT = str(Path(__file__).resolve().parent / "demo_source")
LABEL_TEXT = "SYNTHETIC DEMO"

CLIP_STEMS = [
    "city_sunrise",
    "morning_coffee",
    "rainy_street",
    "subway_train",
    "mountain_sunrise",
    "ocean_waves",
    "night_city",
    "forest_sunlight",
]


# ---------------------------------------------------------------------------
# Small math / colour helpers
# ---------------------------------------------------------------------------

def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if x < lo else hi if x > hi else x


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def remap(t: float, a: float, b: float) -> float:
    return clamp((t - a) / (b - a))


def smooth(t: float) -> float:
    t = clamp(t)
    return t * t * (3.0 - 2.0 * t)


def ease_range(t: float, a: float, b: float) -> float:
    return smooth(remap(t, a, b))


def mixc(a: Sequence[int], b: Sequence[int], p: float) -> tuple[int, int, int]:
    p = clamp(p)
    return (
        int(round(lerp(a[0], b[0], p))),
        int(round(lerp(a[1], b[1], p))),
        int(round(lerp(a[2], b[2], p))),
    )


def rgba(c: Sequence[int], a: int) -> tuple[int, int, int, int]:
    return (int(c[0]), int(c[1]), int(c[2]), int(a))


def mix_stops(a: Sequence[tuple[float, Sequence[int]]],
              b: Sequence[tuple[float, Sequence[int]]], p: float) -> list[tuple[float, tuple[int, int, int]]]:
    return [(a[i][0], mixc(a[i][1], b[i][1], p)) for i in range(len(a))]


def _gradient_image(stops: Sequence[tuple[float, Sequence[int]]], width: int, height: int) -> Image.Image:
    """Vertical multi-stop gradient at the requested pixel size."""
    pos = np.asarray([s[0] for s in stops], dtype=np.float32)
    cols = np.asarray([s[1] for s in stops], dtype=np.float32)
    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)
    rgb = np.stack([np.interp(yy, pos, cols[:, ch]) for ch in range(3)], axis=1)
    rgb = np.clip(rgb + 0.5, 0, 255).astype(np.uint8)
    strip = Image.fromarray(rgb[:, None, :], "RGB")
    if width == 1:
        return strip
    return strip.resize((width, height), Image.Resampling.BILINEAR)


def gradient(stops: Sequence[tuple[float, Sequence[int]]]) -> Image.Image:
    return _gradient_image(stops, WW, HH)


def gradient_panel(stops: Sequence[tuple[float, Sequence[int]]], w: float, h: float) -> Image.Image:
    """Design-sized gradient panel rasterised at device resolution."""
    return _gradient_image(stops, max(1, int(round(w * SS))), max(1, int(round(h * SS))))


def vertical_strip(stops: Sequence[tuple[float, Sequence[int]]], w: float, h: float) -> Image.Image:
    return gradient_panel(stops, w, h)


def new_frame(stops: Sequence[tuple[float, Sequence[int]]]) -> Image.Image:
    return gradient(stops)


# ---------------------------------------------------------------------------
# 1.5x supersampled drawing wrapper
# ---------------------------------------------------------------------------

class Art:
    """ImageDraw proxy that accepts 960x540 design coordinates.

    The wrapped image is WW x HH (device pixels at SS).  Colours may be RGBA;
    Pillow blends them when the draw mode is "RGBA" on an RGB image.
    """

    def __init__(self, img: Image.Image):
        self.img = img
        self.s = SS
        self.d = ImageDraw.Draw(img, "RGBA")

    def _p(self, p: Sequence[float]) -> tuple[float, float]:
        return (float(p[0]) * self.s, float(p[1]) * self.s)

    def _pts(self, pts: Iterable[Sequence[float]]) -> list[tuple[float, float]]:
        return [(float(x) * self.s, float(y) * self.s) for x, y in pts]

    def _box(self, b: Sequence[float]) -> tuple[float, float, float, float]:
        return (b[0] * self.s, b[1] * self.s, b[2] * self.s, b[3] * self.s)

    @staticmethod
    def _w(w: float) -> int:
        return max(1, int(round(float(w) * SS)))

    def polygon(self, pts: Iterable[Sequence[float]], fill=None) -> None:
        self.d.polygon(self._pts(pts), fill=fill)

    def line(self, pts: Iterable[Sequence[float]], fill, width: float = 1.0, joint: str | None = None) -> None:
        p = self._pts(pts)
        if len(p) < 2:
            return
        if joint is None and len(p) > 2:
            joint = "curve"
        self.d.line(p, fill=fill, width=self._w(width), joint=joint)

    def ellipse(self, box: Sequence[float], fill=None, outline=None, width: float = 1.0) -> None:
        self.d.ellipse(self._box(box), fill=fill, outline=outline, width=self._w(width))

    def circle(self, cx: float, cy: float, r: float, fill=None, outline=None, width: float = 1.0) -> None:
        self.d.ellipse(self._box((cx - r, cy - r, cx + r, cy + r)), fill=fill,
                       outline=outline, width=self._w(width))

    def rect(self, box: Sequence[float], fill=None, outline=None, width: float = 1.0) -> None:
        self.d.rectangle(self._box(box), fill=fill, outline=outline, width=self._w(width))

    def rrect(self, box: Sequence[float], radius: float, fill=None, outline=None, width: float = 1.0) -> None:
        self.d.rounded_rectangle(self._box(box), radius=radius * self.s, fill=fill,
                                 outline=outline, width=self._w(width))

    def arc(self, box: Sequence[float], start: float, end: float, fill, width: float = 1.0) -> None:
        self.d.arc(self._box(box), start, end, fill=fill, width=self._w(width))

    def pieslice(self, box: Sequence[float], start: float, end: float, fill=None) -> None:
        self.d.pieslice(self._box(box), start, end, fill=fill)

    def chord(self, box: Sequence[float], start: float, end: float, fill=None, outline=None, width: float = 1.0) -> None:
        self.d.chord(self._box(box), start, end, fill=fill, outline=outline, width=self._w(width))

    def paste(self, src, x: float, y: float, mask: Image.Image | None = None) -> None:
        self.img.paste(src, (int(round(x * self.s)), int(round(y * self.s))), mask)

    def dot(self, cx: float, cy: float, r: float, fill) -> None:
        self.circle(cx, cy, r, fill=fill)


# ---------------------------------------------------------------------------
# Reusable image / mask effects (all cacheable, device resolution)
# ---------------------------------------------------------------------------

_GLOW_CACHE: dict[tuple, Image.Image] = {}
_CLOUD_CACHE: dict[tuple, Image.Image] = {}
_ROUND_MASK_CACHE: dict[tuple, Image.Image] = {}


def glow_mask(rx: float, ry: float, power: float = 2.2, strength: int = 160) -> Image.Image:
    w = max(2, int(round(rx * 2 * SS)))
    h = max(2, int(round(ry * 2 * SS)))
    k = clamp(strength / 255.0)
    key = (w, h, round(power, 3), round(k, 3))
    m = _GLOW_CACHE.get(key)
    if m is None:
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        nx = (xx - (w - 1) / 2.0) / max(1.0, w / 2.0)
        ny = (yy - (h - 1) / 2.0) / max(1.0, h / 2.0)
        rr = np.sqrt(nx * nx + ny * ny)
        arr = np.clip(1.0 - rr, 0.0, 1.0) ** power * (255.0 * k)
        m = Image.fromarray(np.clip(arr + 0.5, 0, 255).astype(np.uint8), "L")
        _GLOW_CACHE[key] = m
    return m


def draw_glow(img: Image.Image, cx: float, cy: float, rx: float, ry: float | None = None,
              color: Sequence[int] = (255, 227, 166), strength: int = 150,
              power: float = 2.2) -> None:
    """Paste a soft elliptical light halo; opaque-colour + radial-alpha mask."""
    if ry is None:
        ry = rx
    rx = max(0.5, rx)
    ry = max(0.5, ry)
    m = glow_mask(rx, ry, power, strength)
    img.paste(tuple(int(c) for c in color[:3]),
              (int(round((cx - rx) * SS)), int(round((cy - ry) * SS))), m)


def make_cloud_mask(w: float, h: float, seed: int, n: int = 6, blur: float = 4.0,
                    opacity: int = 220, style: str = "cumulus") -> Image.Image:
    """Soft cloud alpha mask at device resolution, from overlapping puffs."""
    key = (round(w, 2), round(h, 2), seed, n, round(blur, 2), opacity, style)
    cached = _CLOUD_CACHE.get(key)
    if cached is not None:
        return cached
    mw, mh = max(4, int(round(w * SS))), max(4, int(round(h * SS)))
    m = Image.new("L", (mw, mh), 0)
    md = ImageDraw.Draw(m)
    rng = random.Random(seed)
    if style == "wisp":
        for _ in range(n):
            cx = rng.uniform(0.16, 0.84) * mw
            cy = rng.uniform(0.35, 0.65) * mh
            rx = min(rng.uniform(0.12, 0.30) * mw, cx - 0.03 * mw, 0.97 * mw - cx)
            ry = min(rng.uniform(0.05, 0.12) * mh, cy - 0.06 * mh, 0.94 * mh - cy)
            md.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=255)
    else:
        for i in range(n):
            cx = rng.uniform(0.20, 0.80) * mw
            cy = rng.uniform(0.48, 0.68) * mh
            rx = rng.uniform(0.11, 0.23) * mw
            ry = rng.uniform(0.16, 0.30) * mh
            rx = min(rx, cx - 0.04 * mw, 0.96 * mw - cx)
            ry = min(ry, cy - 0.05 * mh, 0.95 * mh - cy)
            md.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=255)
        # a low, wide base to bind the puffs together
        x0, x1 = 0.12 * mw, 0.88 * mw
        yc, ry = 0.68 * mh, 0.14 * mh
        md.ellipse((x0, yc - ry, x1, yc + ry), fill=235)
    if blur > 0:
        m = m.filter(ImageFilter.GaussianBlur(blur * SS))
    if opacity < 255:
        m = m.point(lambda v: int(v * opacity / 255.0))
    _CLOUD_CACHE[key] = m
    return m


def mask_scaled(mask: Image.Image, factor: float) -> Image.Image:
    """Return a copy of an L mask multiplied by factor (0..1)."""
    factor = clamp(factor)
    if factor >= 0.999:
        return mask
    return mask.point(lambda v: int(v * factor))


def rounded_mask(w: float, h: float, radius: float) -> Image.Image:
    key = (round(w, 2), round(h, 2), round(radius, 2))
    m = _ROUND_MASK_CACHE.get(key)
    if m is None:
        mw, mh = max(2, int(round(w * SS))), max(2, int(round(h * SS)))
        m = Image.new("L", (mw, mh), 0)
        ImageDraw.Draw(m).rounded_rectangle((0, 0, mw - 1, mh - 1), radius=radius * SS, fill=255)
        _ROUND_MASK_CACHE[key] = m
    return m


def paste_cloud(img: Image.Image, x: float, y: float, mask: Image.Image, color: Sequence[int],
                opacity: float = 1.0) -> None:
    m = mask_scaled(mask, opacity)
    img.paste(tuple(int(c) for c in color[:3]),
              (int(round(x * SS)), int(round(y * SS))), m)


def make_stars(n: int, seed: int, xlim: tuple[float, float] = (0, W),
               ylim: tuple[float, float] = (0, 300),
               rmin: float = 0.45, rmax: float = 1.5) -> list[tuple[float, float, float, float, float, int]]:
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        x = rng.uniform(*xlim)
        y = rng.uniform(*ylim)
        r = rng.uniform(rmin, rmax) * (0.7 + 0.6 * (1.0 - y / max(1.0, ylim[1])))
        phase = rng.uniform(0, math.tau)
        speed = rng.uniform(0.7, 2.4)
        alpha = rng.randint(150, 245)
        out.append((x, y, r, phase, speed, alpha))
    return out


def draw_stars(a: Art, stars: Sequence[tuple[float, float, float, float, float, int]],
               t: float, strength: float = 1.0, color: Sequence[int] = (232, 238, 255)) -> None:
    if strength <= 0.01:
        return
    for x, y, r, phase, speed, base_a in stars:
        tw = 0.62 + 0.38 * (0.5 + 0.5 * math.sin(t * speed + phase))
        alpha = int(clamp(base_a * tw * strength, 0, 255))
        if alpha < 4:
            continue
        a.circle(x, y, r, fill=rgba(color, alpha))
        if r >= 1.45 and alpha > 100:
            a.line([(x - r * 2.6, y), (x + r * 2.6, y)], fill=rgba(color, int(alpha * 0.55)), width=0.6)
            a.line([(x, y - r * 2.7), (x, y + r * 2.7)], fill=rgba(color, int(alpha * 0.55)), width=0.6)


def ellipse_points(cx: float, cy: float, rx: float, ry: float, n: int = 36,
                   angle: float = 0.0) -> list[tuple[float, float]]:
    pts = []
    ca, sa = math.cos(angle), math.sin(angle)
    for i in range(n):
        th = math.tau * i / n
        ex, ey = math.cos(th) * rx, math.sin(th) * ry
        pts.append((cx + ex * ca - ey * sa, cy + ex * sa + ey * ca))
    return pts


def leaf_polygon(cx: float, cy: float, length: float, width: float, angle: float) -> list[tuple[float, float]]:
    """Pointed leaf silhouette as a small rotated polygon."""
    ca, sa = math.cos(angle), math.sin(angle)
    local = [(-0.50, 0.0), (-0.20, -0.46), (0.10, -0.50), (0.42, -0.22),
             (0.55, 0.0), (0.42, 0.22), (0.10, 0.50), (-0.20, 0.46)]
    pts = []
    for u, v in local:
        x, y = u * length, v * width
        pts.append((cx + x * ca - y * sa, cy + x * sa + y * ca))
    return pts


def draw_sun(img: Image.Image, cx: float, cy: float, r: float, glow_r: float,
             core=(255, 243, 198), glow=(255, 203, 132), strength: int = 168) -> None:
    draw_glow(img, cx, cy, glow_r, glow_r * 0.92, glow, strength=strength, power=2.1)
    draw_glow(img, cx, cy, r * 2.0, r * 2.0, core, strength=120, power=2.8)


# ---------------------------------------------------------------------------
# Final-pass grain / vignette / synthetic label (applied at 960x540)
# ---------------------------------------------------------------------------

_FINAL_CACHE: dict[str, object] = {}


def _final_assets():
    if _FINAL_CACHE:
        return _FINAL_CACHE
    # gentle vignette
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    nx = (xx - (W - 1) / 2.0) / (W / 2.0)
    ny = (yy - (H - 1) / 2.0) / (H / 2.0)
    rr = np.sqrt(nx * nx * 0.90 + ny * ny * 1.05)
    va = np.clip((rr - 0.58) / 0.62, 0.0, 1.0) ** 1.6 * 105.0
    vig = Image.fromarray(np.clip(va + 0.5, 0, 255).astype(np.uint8), "L")
    # fine monochrome film grain around mid grey
    rng = np.random.default_rng(20261223)
    g = rng.normal(128.0, 27.0, (H, W, 1)).astype(np.float32)
    chroma = rng.normal(0.0, 2.2, (H, W, 3)).astype(np.float32)
    grain = np.clip(g + chroma + 0.5, 0, 255).astype(np.uint8)

    # tiny persistent corner badge
    font = None
    for fp in (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            if os.path.exists(fp):
                font = ImageFont.truetype(fp, 10)
                break
        except Exception:
            font = None
    if font is None:
        try:
            font = ImageFont.load_default(size=10)
        except TypeError:
            font = ImageFont.load_default()
    probe = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    pd = ImageDraw.Draw(probe)
    bb = pd.textbbox((0, 0), LABEL_TEXT, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    pad_x, pad_y = 6, 3
    bw, bh = tw + pad_x * 2, th + pad_y * 2 + 1
    badge = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    bd = ImageDraw.Draw(badge)
    bd.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=5, fill=(9, 12, 21, 118))
    bd.text((pad_x - bb[0], pad_y - bb[1]), LABEL_TEXT, font=font, fill=(247, 245, 238, 206))
    badge_rgb = badge.convert("RGB")
    badge_a = badge.getchannel("A")

    _FINAL_CACHE.update(vig=vig, grain=Image.fromarray(grain, "RGB"),
                        badge_rgb=badge_rgb, badge_a=badge_a)
    return _FINAL_CACHE


def finish_frame(img: Image.Image) -> Image.Image:
    """Downsample, add subtle vignette/grain, and stamp the persistent label."""
    if img.size != (W, H):
        small = img.resize((W, H), Image.Resampling.LANCZOS)
    else:
        small = img.copy()
    assets = _final_assets()
    small.paste((7, 10, 22), (0, 0), assets["vig"])
    small = Image.blend(small, assets["grain"], 0.028)
    badge_rgb, badge_a = assets["badge_rgb"], assets["badge_a"]
    bx, by = W - badge_rgb.width - 10, H - badge_rgb.height - 8
    small.paste(badge_rgb, (bx, by), badge_a)
    return small


def polygon_mask(points: Iterable[Sequence[float]], w: float, h: float) -> Image.Image:
    """Device-resolution L mask for a polygon given in local design coords."""
    mw, mh = max(2, int(round(w * SS))), max(2, int(round(h * SS)))
    m = Image.new("L", (mw, mh), 0)
    ImageDraw.Draw(m).polygon([(x * SS, y * SS) for x, y in points], fill=255)
    return m


def make_windows(bx: float, by_top: float, bw: float, bh: float, base_y: float,
                 col_step: float, row_step: float, win_w: float, win_h: float,
                 seed: int, margin_x: float = 7.0, margin_top: float = 11.0,
                 margin_bottom: float = 8.0) -> list[dict]:
    """Grid of window rectangles with deterministic lit-ranks and colours."""
    rng = random.Random(seed)
    top = by_top + margin_top
    bottom = base_y - margin_bottom
    cols = max(1, int((bw - margin_x * 2 + (col_step - win_w)) // col_step))
    rows = max(1, int((bottom - top - win_h) // row_step) + 1)
    total_w = (cols - 1) * col_step + win_w
    x0 = bx + (bw - total_w) / 2.0
    warm = [(255, 208, 114), (255, 184, 101), (255, 227, 157), (255, 195, 126), (250, 171, 101)]
    out = []
    for r in range(rows):
        for c in range(cols):
            x = x0 + c * col_step
            y = top + r * row_step
            if rng.random() < 0.11:
                col = (135, 218, 243)
            else:
                col = rng.choice(warm)
            out.append({
                "box": (x, y, x + win_w, y + win_h),
                "rank": rng.random(),
                "color": col,
                "alpha": rng.randint(190, 255),
            })
    return out


def draw_window_grid(a: Art, windows: Sequence[dict], lit_fraction: float,
                     dim: float = 1.0) -> None:
    for wd in windows:
        if wd["rank"] < lit_fraction:
            col = wd["color"]
            alpha = int(clamp(wd["alpha"] * dim, 0, 255))
            a.rect(wd["box"], fill=rgba(col, alpha))


# ===========================================================================
# 1. CITY SUNRISE — lavender-orange dawn, skyline, window lights
# ===========================================================================

class CitySunrise:
    SKY_PRE = [
        (0.00, (17, 16, 56)), (0.30, (50, 35, 105)), (0.55, (121, 77, 145)),
        (0.76, (213, 115, 140)), (0.90, (247, 160, 121)), (1.00, (255, 196, 126)),
    ]
    SKY_POST = [
        (0.00, (43, 42, 109)), (0.30, (92, 70, 151)), (0.55, (165, 95, 161)),
        (0.76, (246, 137, 135)), (0.90, (255, 181, 112)), (1.00, (255, 224, 151)),
    ]

    def __init__(self):
        self.stars = make_stars(48, 121, ylim=(0, 290), rmin=0.45, rmax=1.45)
        self.sun_x = 650.0
        self.cloud_specs = [
            (25, 96, 260, 62, 31, 3.5, 0.46),
            (310, 154, 200, 50, 44, 2.5, 0.36),
            (548, 88, 250, 60, 58, 4.0, 0.42),
            (718, 165, 190, 46, 71, 2.8, 0.34),
        ]
        self.cloud_masks = [
            make_cloud_mask(w, h, seed, n=6, blur=5.0, opacity=235, style="wisp")
            for (_, _, w, h, seed, _, _) in self.cloud_specs
        ]
        self.birds = [
            (392, 211, 18.0, -2.4, 8.0, 0.2, -8),
            (430, 229, 21.0, -3.0, 6.5, 1.7, -10),
            (470, 204, 16.0, -1.9, 7.0, 2.5, -7),
            (512, 243, 19.0, -2.7, 5.8, 4.0, -9),
            (548, 220, 20.0, -2.2, 6.6, 5.3, -8),
        ]
        # (x, width, top_y, base_y, seed)
        self.far_blocks = [
            (-30, 70, 360, 404, 1), (35, 48, 351, 404, 2), (78, 32, 374, 404, 3),
            (108, 55, 365, 404, 4), (160, 40, 343, 404, 5), (196, 58, 372, 404, 6),
            (250, 46, 355, 404, 7), (292, 62, 370, 404, 8), (350, 44, 346, 404, 9),
            (390, 58, 377, 404, 10), (444, 45, 361, 404, 11), (486, 62, 375, 404, 12),
            (545, 52, 384, 404, 13), (594, 34, 372, 404, 14), (626, 52, 388, 404, 15),
            (676, 46, 370, 404, 16), (718, 54, 382, 404, 17), (770, 44, 353, 404, 18),
            (810, 62, 366, 404, 19), (868, 38, 345, 404, 20), (902, 66, 373, 404, 21),
            (964, 40, 356, 404, 22),
        ]
        self.mid_blocks = [
            (-35, 95, 294, 421, 31), (56, 70, 270, 421, 32), (122, 66, 340, 421, 33),
            (184, 92, 288, 421, 34), (272, 72, 325, 421, 35), (340, 58, 356, 421, 36),
            (394, 88, 305, 421, 37), (478, 70, 337, 421, 38), (542, 82, 365, 421, 39),
            (714, 70, 350, 421, 40), (778, 84, 305, 421, 41), (858, 72, 280, 421, 42),
            (926, 52, 322, 421, 43),
        ]
        self.near_blocks = [
            (-30, 225, 375, 548, 51), (193, 118, 455, 548, 52),
            (311, 128, 470, 548, 55), (424, 146, 456, 548, 56),
            (565, 72, 468, 548, 57), (635, 121, 458, 548, 53),
            (755, 235, 411, 548, 54),
        ]
        self.far_windows: list[dict] = []
        for i, (x, w, top, base, seed) in enumerate(self.far_blocks):
            self.far_windows += make_windows(x, top, w, base - top, base, 8.0, 9.0, 2.4, 3.4,
                                             seed + 100, margin_x=4, margin_top=6, margin_bottom=4)
        self.mid_windows: list[dict] = []
        for i, (x, w, top, base, seed) in enumerate(self.mid_blocks):
            self.mid_windows += make_windows(x, top, w, base - top, base, 10.5, 13.5, 4.8, 6.8,
                                             seed + 200, margin_x=7, margin_top=10, margin_bottom=7)
        self.near_windows: list[dict] = []
        for i, (x, w, top, base, seed) in enumerate(self.near_blocks):
            self.near_windows += make_windows(x, top, w, base - top, base, 18.0, 21.0, 8.0, 10.0,
                                              seed + 300, margin_x=13, margin_top=18, margin_bottom=9)

    def _draw_roof_details(self, a: Art, p: float, near_c: tuple[int, int, int],
                           mid_c: tuple[int, int, int]) -> None:
        # mid-distance antennae and water tower silhouettes
        detail = mixc(mid_c, (20, 18, 54), 0.30)
        a.line([(870, 280), (870, 247)], fill=detail, width=2.0)
        a.line([(860, 259), (880, 259)], fill=detail, width=1.5)
        a.line([(864, 269), (876, 269)], fill=detail, width=1.5)
        a.line([(430, 306), (430, 277)], fill=detail, width=1.8)
        a.line([(423, 288), (437, 288)], fill=detail, width=1.3)
        # water tank on mid-left roof
        a.rect((118, 309, 146, 338), fill=detail)
        a.polygon([(114, 309), (132, 297), (150, 309)], fill=detail)
        a.line([(122, 338), (122, 344)], fill=detail, width=2.0)
        a.line([(142, 338), (142, 344)], fill=detail, width=2.0)

        # near left penthouse + water tank + television aerial
        step_c = mixc(near_c, (78, 47, 93), 0.25)
        a.rect((28, 344, 126, 379), fill=step_c)
        a.rect((22, 340, 132, 346), fill=mixc(step_c, (120, 68, 111), 0.20))
        a.rect((143, 345, 193, 378), fill=step_c)
        a.ellipse((139, 338, 197, 352), fill=mixc(step_c, (100, 60, 104), 0.28))
        a.line([(150, 378), (154, 391)], fill=near_c, width=2.5)
        a.line([(184, 378), (180, 391)], fill=near_c, width=2.5)
        a.line([(64, 344), (64, 301)], fill=detail, width=2.2)
        a.line([(51, 320), (77, 320)], fill=detail, width=1.6)
        a.line([(55, 310), (73, 310)], fill=detail, width=1.4)
        a.line([(51, 320), (64, 310), (77, 320)], fill=rgba(detail, 170), width=1.0)
        # right roof step + mast
        a.rect((783, 392, 873, 414), fill=step_c)
        a.line([(844, 392), (844, 354)], fill=detail, width=2.2)
        a.line([(834, 369), (854, 369)], fill=detail, width=1.6)
        a.line([(838, 360), (850, 360)], fill=detail, width=1.4)
        # little roof rail on the low foreground blocks
        a.line([(198, 454), (304, 454)], fill=detail, width=1.4)
        for xx in (202, 222, 242, 262, 282, 302):
            a.line([(xx, 445), (xx, 455)], fill=detail, width=1.2)
        a.line([(640, 458), (750, 458)], fill=detail, width=1.4)

    def render(self, t: float) -> Image.Image:
        p = ease_range(t, 0.3, 7.5)
        img = new_frame(mix_stops(self.SKY_PRE, self.SKY_POST, p))
        a = Art(img)

        draw_stars(a, self.stars, t, strength=(1.0 - p) * 0.95)

        cloud_col = mixc((154, 121, 190), (255, 191, 171), p)
        for (x, y, w, h, seed, speed, op), mask in zip(self.cloud_specs, self.cloud_masks):
            dx = x + speed * t
            paste_cloud(img, dx, y - 1.2 * math.sin(t * 0.24 + seed), mask, cloud_col, op * (0.85 + 0.15 * p))

        # wide warm band hugging the horizon
        draw_glow(img, 650, 416, 500, 96,
                  mixc((235, 132, 139), (255, 182, 108), p), strength=78, power=1.7)

        sun_t = ease_range(t, 0.45, 7.7)
        sy = lerp(417.0, 210.0, sun_t)
        sx = self.sun_x
        draw_sun(img, sx, sy, 33.0, 182.0 + 48.0 * p,
                 core=(255, 224, 132), glow=mixc((255, 166, 112), (255, 202, 113), p),
                 strength=148 + 28 * p)
        # a bright inner core keeps the disc readable through its glow
        a = Art(img)
        a.circle(sx, sy, 30.0, fill=(255, 216, 121))
        a.circle(sx - 8, sy - 7, 21.0, fill=(255, 241, 169, 150))

        # five small birds crossing the bright side of the sky
        for bx, by, vx, vy, size, ph, drift in self.birds:
            x = bx + vx * t + drift
            y = by + vy * t + 2.2 * math.sin(t * 0.9 + ph)
            flap = math.sin(t * 6.2 + ph)
            a.line([(x - size, y - 3.0 * flap), (x - size * 0.35, y - 1.0),
                    (x, y), (x + size * 0.35, y - 1.0), (x + size, y - 3.0 * flap)],
                   fill=(48, 37, 81, 200), width=1.6)

        # ----- far skyline -----
        far_c = mixc((84, 66, 128), (122, 82, 143), p)
        mid_c = mixc((48, 38, 92), (79, 45, 104), p)
        near_c = mixc((21, 18, 50), (39, 23, 58), p)
        for x, w, top, base, seed in self.far_blocks:
            a.rect((x, top, x + w, base + 2), fill=far_c)
        draw_window_grid(a, self.far_windows, lerp(0.80, 0.38, p), dim=0.88)
        draw_glow(img, 650, 408, 310, 46,
                  mixc((239, 141, 132), (255, 186, 118), p), strength=34, power=1.8)
        a = Art(img)

        # ----- mid skyline -----
        for x, w, top, base, seed in self.mid_blocks:
            a.rect((x, top, x + w, base + 2), fill=mid_c)
            # subtle lit edge on the sun-facing side of some towers
            if x < 650:
                a.line([(x + w, top + 4), (x + w, base - 4)],
                       fill=rgba(mixc(mid_c, (246, 147, 132), 0.32), 75), width=1.2)
        self._draw_roof_details(a, p, near_c, mid_c)
        draw_window_grid(a, self.mid_windows, lerp(0.82, 0.43, p), dim=0.96)
        draw_glow(img, 650, 425, 360, 36,
                  mixc((237, 140, 128), (255, 186, 116), p), strength=22, power=1.8)
        a = Art(img)

        # ground / lower-city mass so the bright horizon never shows through
        # the gaps between foreground blocks
        ground_c = mixc((24, 21, 56), (44, 27, 64), p)
        a.polygon([(-20, 421), (980, 421), (980, 546), (-20, 546)], fill=ground_c)

        # ----- foreground buildings -----
        for x, w, top, base, seed in self.near_blocks:
            a.rect((x, top, x + w, base + 4), fill=near_c)
            a.line([(x, top + 3), (x + w, top + 3)],
                   fill=rgba(mixc(near_c, (125, 78, 112), 0.42), 175), width=1.5)
        self._draw_roof_details(a, p, near_c, mid_c)
        draw_window_grid(a, self.near_windows, lerp(0.84, 0.48, p), dim=1.0)

        # red aircraft-warning beacons blink on two masts
        for bx, by, ph in ((64, 299, 0.2), (844, 352, 2.0)):
            blink = 0.5 + 0.5 * math.sin(t * 3.2 + ph)
            if blink > 0.35:
                draw_glow(img, bx, by, 9, 9, (255, 95, 95), strength=int(120 * blink), power=2.0)
                a.circle(bx, by, 2.2, fill=(255, 150, 138, int(160 + 95 * blink)))

        # dark foreground roof lip anchors the lower edge
        a.polygon([(-10, 540), (-10, 526), (206, 516), (206, 540)], fill=(17, 15, 41, 175))
        a.polygon([(752, 540), (752, 521), (970, 532), (970, 540)], fill=(17, 15, 41, 175))
        return finish_frame(img)


# ===========================================================================
# 2. MORNING COFFEE — cozy desk, coffee steam, notebook, window light, plant
# ===========================================================================

class MorningCoffee:
    def __init__(self):
        self.base = self._build_base()
        self.leaf_specs = [
            (842, 353, 102, 27, -95, (45, 105, 77), 0.2),
            (840, 352, 122, 27, -69, (63, 128, 85), 1.1),
            (844, 354, 94, 25, -123, (51, 113, 80), 2.0),
            (847, 351, 136, 26, -88, (72, 137, 88), 0.7),
            (849, 352, 111, 25, -50, (46, 107, 79), 2.6),
            (841, 355, 83, 24, -150, (82, 145, 92), 3.2),
            (850, 355, 80, 23, -27, (56, 120, 83), 1.7),
            (844, 350, 86, 22, -108, (85, 148, 97), 4.0),
        ]
        rng = random.Random(502)
        self.motes = []
        for _ in range(34):
            x0 = rng.uniform(280, 830)
            y0 = rng.uniform(150, 470)
            # favour the slanted light corridor
            if not (170 < y0 - 0.55 * (x0 - 300) + 130 < 560):
                y0 = 250 + 0.45 * (x0 - 280) + rng.uniform(-100, 110)
            self.motes.append((x0, y0, rng.uniform(0.7, 2.0), rng.uniform(0, math.tau),
                               rng.uniform(0.5, 1.3), rng.uniform(6, 17), rng.uniform(8, 22)))
        self.steam_w, self.steam_h = 200.0, 245.0
        self.steam_x, self.steam_y = 630.0, 122.0

    def _build_base(self) -> Image.Image:
        img = new_frame([(0.0, (243, 224, 195)), (0.55, (232, 207, 173)), (1.0, (213, 180, 145))])
        a = Art(img)

        # quiet wall panelling hints
        for xx in (443, 469, 590, 612):
            a.line([(xx, 0), (xx, 338)], fill=(188, 153, 124, 28), width=1.0)
        for yy in (28, 56, 84, 112, 140, 168, 196, 224, 252, 280, 308, 336):
            a.line([(440, yy), (642, yy)], fill=(255, 247, 224, 16), width=1.0)

        # ---- window frame ----
        a.rrect((52, 32, 404, 326), radius=9, fill=(94, 62, 45), outline=(67, 43, 33), width=2.0)
        a.rrect((61, 41, 395, 317), radius=5, fill=(133, 96, 67))

        # window view painted locally, then clipped to the glass
        win = gradient_panel([
            (0.00, (123, 189, 202)), (0.42, (181, 224, 216)),
            (0.70, (233, 233, 205)), (1.00, (154, 182, 146)),
        ], 312, 256)
        wa = Art(win)
        draw_glow(win, 247, 62, 98, 98, (255, 235, 174), strength=145, power=2.0)
        wa.circle(247, 62, 25, fill=(255, 247, 203))
        wa.circle(240, 55, 18, fill=(255, 252, 229, 105))
        # soft cloud and hazy far hills
        cwm = make_cloud_mask(108, 29, 70, n=5, blur=3.0, opacity=195, style="wisp")
        paste_cloud(win, 30, 98, cwm, (252, 242, 220), 0.75)
        wa.polygon([(0, 187), (38, 163), (87, 179), (137, 158), (199, 174), (258, 152),
                    (312, 172), (312, 256), (0, 256)], fill=(137, 168, 145))
        wa.polygon([(0, 207), (55, 187), (121, 200), (182, 181), (246, 194), (312, 180),
                    (312, 256), (0, 256)], fill=(92, 144, 113))
        # distant tree crowns near the bottom of the pane
        for cx, cy, r, col in ((45, 225, 42, (67, 122, 93)), (106, 237, 45, (53, 106, 84)),
                               (180, 230, 36, (78, 130, 92)), (249, 239, 46, (48, 102, 82)),
                               (297, 237, 34, (68, 121, 88))):
            wa.circle(cx, cy, r, fill=col)
            wa.circle(cx - r * 0.35, cy - r * 0.26, r * 0.58, fill=mixc(col, (156, 183, 122), 0.24))
        wa.polygon([(0, 238), (70, 226), (160, 238), (236, 229), (312, 241), (312, 256), (0, 256)],
                   fill=(48, 98, 81))
        # diagonal glass sheen
        wa.polygon([(22, 256), (85, 0), (112, 0), (48, 256)], fill=(236, 250, 245, 20))
        wa.polygon([(126, 256), (189, 0), (199, 0), (136, 256)], fill=(236, 250, 245, 13))
        a.paste(win, 66, 47, rounded_mask(312, 256, 3))

        # muntins
        a.rect((218, 47, 226, 303), fill=(103, 68, 49))
        a.rect((66, 169, 378, 177), fill=(103, 68, 49))
        a.line([(227, 48), (227, 302)], fill=(165, 121, 82, 130), width=1.2)
        a.line([(67, 169), (377, 169)], fill=(165, 121, 82, 130), width=1.2)
        # window sill
        a.rrect((42, 307, 411, 325), radius=4, fill=(119, 79, 52))
        a.rect((42, 307, 411, 313), fill=(170, 121, 81))
        a.rect((52, 324, 401, 329), fill=(92, 60, 42, 145))

        # sheer curtains with shaded folds
        a.polygon([(46, 30), (116, 36), (107, 164), (94, 306), (48, 320)], fill=(250, 236, 212, 238))
        a.polygon([(112, 36), (129, 40), (114, 125), (109, 173), (96, 297), (91, 301)], fill=(200, 169, 140, 105))
        a.polygon([(59, 33), (78, 35), (73, 155), (61, 312), (48, 318)], fill=(220, 196, 167, 105))
        a.line([(84, 38), (72, 170), (63, 306)], fill=(203, 174, 144, 105), width=2.0)
        a.polygon([(350, 33), (414, 30), (418, 320), (366, 305), (347, 168)],
                  fill=(250, 235, 209, 226))
        a.polygon([(365, 34), (386, 32), (385, 160), (377, 307), (365, 302)],
                  fill=(215, 188, 158, 105))
        a.line([(390, 37), (396, 174), (402, 312)], fill=(199, 170, 143, 110), width=2.0)
        # curtain rod
        a.line([(34, 27), (418, 27)], fill=(95, 62, 44), width=4.0)
        a.circle(32, 27, 6, fill=(143, 98, 64))
        a.circle(420, 27, 6, fill=(143, 98, 64))

        # ---- round wall plate with a tiny botanical motif ----
        a.circle(691, 131, 47, fill=(141, 92, 67, 40))
        a.circle(686, 126, 45, fill=(188, 130, 97))
        a.circle(686, 126, 38, fill=(232, 209, 175))
        a.circle(686, 126, 33, outline=(194, 157, 121, 180), width=1.4)
        for k in range(6):
            ang = -math.pi / 2 + (k - 2.5) * 0.48
            px = 686 + 22 * math.cos(ang)
            py = 129 + 22 * math.sin(ang)
            a.polygon(leaf_polygon(px, py, 19, 8, ang), fill=(105, 137, 100, 220))
        a.line([(686, 146), (686, 111), (689, 103)], fill=(87, 112, 86), width=2.0)
        a.line([(686, 138), (670, 125)], fill=(87, 112, 86), width=1.4)
        a.line([(686, 131), (702, 117)], fill=(87, 112, 86), width=1.4)
        a.line([(646, 80), (726, 80)], fill=(151, 112, 84, 115), width=1.2)
        a.line([(674, 80), (686, 88), (698, 80)], fill=(151, 112, 84, 160), width=1.1)

        # ---- wooden desk top (slanted back edge) ----
        desk_w, desk_h = 960.0, 208.0
        desk_y = 332.0
        desk = gradient_panel([(0.0, (196, 139, 91)), (0.36, (173, 116, 74)),
                               (0.76, (147, 96, 62)), (1.0, (118, 74, 48))], desk_w, desk_h)
        dm = polygon_mask([(0, 23), (960, 4), (960, 208), (0, 208)], desk_w, desk_h)
        a.paste(desk, 0, desk_y, dm)
        # dark underside of the desk's back lip
        a.line([(0, 355), (960, 336)], fill=(89, 57, 41, 205), width=2.2)
        a.line([(0, 359), (960, 340)], fill=(224, 174, 118, 105), width=1.4)
        # wood grain
        rng = random.Random(611)
        for i in range(16):
            yy = 363 + i * 10.3 + rng.uniform(-2, 2)
            x0 = rng.uniform(-40, 180)
            x1 = rng.uniform(800, 1000)
            bend = rng.uniform(2, 5)
            pts = [(x0 + (x1 - x0) * u, yy + (336 - 350) * 0 + 0.0 + bend * math.sin(u * 5.0 + i))
                   for u in [j / 8 for j in range(9)]]
            # slight perspective tilt matching the desk edge
            pts = [(px, py - (px - 480) * 0.018) for px, py in pts]
            col = (90, 57, 39, rng.randint(26, 54)) if i % 2 else (245, 192, 131, rng.randint(18, 38))
            a.line(pts, fill=col, width=rng.uniform(0.8, 1.6))
        # warm highlight patch at the window side
        a.polygon([(0, 360), (260, 350), (470, 540), (0, 540)], fill=(255, 220, 165, 22))

        # ---- open notebook ----
        a.polygon([(342, 410), (470, 393), (492, 466), (360, 480)], fill=(66, 39, 32, 65))
        a.polygon([(468, 393), (600, 387), (618, 458), (492, 466)], fill=(66, 39, 32, 55))
        la = (326, 395)
        lb = (451, 379)
        lc = (585, 373)
        ld = (472, 453)
        le = (344, 468)
        a.polygon([la, lb, ld, le], fill=(251, 239, 214))
        a.polygon([lb, lc, ld, (472, 453)], fill=(246, 232, 205))
        # page thickness
        a.line([le, ld, (602, 444)], fill=(190, 161, 127), width=2.4)
        a.line([le, (344, 471), (474, 456), (604, 447)], fill=(238, 221, 192), width=1.6)
        # centre gutter
        a.line([lb, ld], fill=(121, 86, 66), width=2.2)
        a.line([(lb[0] + 3, lb[1] + 1), (ld[0] + 3, ld[1] - 1)], fill=(205, 181, 149, 160), width=1.2)
        # ruled lines + scribbled handwriting (no readable words)
        for f in (0.28, 0.45, 0.62, 0.78, 0.91):
            el = (lerp(la[0], le[0], f), lerp(la[1], le[1], f))
            er = (lerp(lb[0], ld[0], f), lerp(lb[1], ld[1], f))
            a.line([el, er], fill=(158, 133, 105, 115), width=1.0)
            er2 = (lerp(lc[0], ld[0], f), lerp(lc[1], ld[1], f))
            er1 = (lerp(lb[0], ld[0], f) + 6, lerp(lb[1], ld[1], f))
            a.line([er1, er2], fill=(158, 133, 105, 115), width=1.0)
        for row, f0 in enumerate((0.28, 0.45, 0.62, 0.78)):
            yy = 407 + row * 13.5
            x0 = 362 + row * 2
            pts = []
            for j in range(12):
                u = j / 11.0
                pts.append((x0 + u * (68 - row * 4), yy + (336 - 350) * 0 - 0.08 * (68 - row * 4) * u
                            + 1.4 * math.sin(j * 2.3 + row)))
            a.line(pts, fill=(78, 79, 82, 150), width=1.2)
        # tiny doodled heart and underline on left page
        hx, hy = 393, 442
        a.line([(hx, hy + 4), (hx - 6, hy - 2), (hx - 3, hy - 6), (hx, hy - 2),
                (hx + 3, hy - 6), (hx + 6, hy - 2), (hx, hy + 4)], fill=(174, 103, 87, 195), width=1.3)
        # ribbon bookmark
        a.polygon([(448, 379), (455, 380), (462, 472), (454, 466), (447, 474)], fill=(148, 76, 63))
        # pen across the right page
        a.line([(508, 402), (583, 427)], fill=(38, 48, 54, 65), width=7.0)
        a.line([(505, 399), (579, 424)], fill=(28, 83, 88), width=5.2)
        a.line([(506, 399), (547, 412)], fill=(70, 133, 132, 175), width=1.4)
        a.line([(547, 411), (563, 417)], fill=(227, 179, 88), width=2.2)
        a.line([(574, 422), (585, 426)], fill=(213, 192, 150), width=1.8)
        a.circle(587, 427, 1.6, fill=(47, 43, 42))

        # ---- coffee cup and saucer ----
        a.ellipse((645, 427, 823, 454), fill=(82, 52, 36, 65))
        a.ellipse((648, 408, 816, 444), fill=(213, 193, 168))
        a.ellipse((651, 408, 812, 437), fill=(239, 225, 202))
        a.ellipse((663, 413, 800, 433), fill=(221, 204, 180))
        # handle (drawn behind the cup body)
        a.ellipse((765, 366, 824, 411), outline=(224, 205, 181), width=9.0)
        a.arc((770, 372, 817, 405), -72, 78, fill=(174, 148, 127), width=2.0)
        # body
        a.polygon([(675, 359), (778, 359), (771, 398), (755, 417), (701, 418), (683, 401)],
                  fill=(244, 232, 212))
        a.polygon([(744, 360), (778, 360), (771, 398), (755, 417), (736, 418), (741, 392)],
                  fill=(199, 177, 156, 150))
        a.polygon([(684, 362), (694, 362), (695, 397), (689, 399)], fill=(255, 246, 227, 160))
        a.line([(679, 393), (773, 393)], fill=(42, 101, 102), width=6.0)
        a.line([(680, 391), (773, 391)], fill=(87, 144, 137, 150), width=1.4)
        # rim + coffee surface
        a.ellipse((673, 347, 780, 374), fill=(224, 207, 187))
        a.ellipse((677, 349, 776, 370), fill=(248, 238, 221))
        a.ellipse((682, 351, 771, 368), fill=(73, 44, 30))
        a.ellipse((687, 353, 765, 366), fill=(92, 55, 34))
        a.arc((692, 354, 752, 365), 184, 312, fill=(158, 100, 62), width=2.2)
        a.arc((700, 356, 744, 363), 10, 150, fill=(203, 145, 96, 195), width=1.4)
        a.ellipse((715, 357, 729, 362), fill=(183, 123, 79, 150))
        # saucer front glint + small spoon handle
        a.arc((656, 411, 808, 439), 24, 151, fill=(254, 248, 232, 200), width=1.8)
        a.line([(800, 426), (842, 419)], fill=(176, 160, 145), width=3.0)
        a.line([(800, 425), (842, 418)], fill=(248, 240, 222), width=1.1)
        a.ellipse((838, 414, 850, 421), fill=(196, 179, 158))

        # ---- plant pot (leaves are painted dynamically every frame) ----
        a.ellipse((814, 421, 886, 438), fill=(68, 43, 33, 62))
        a.polygon([(812, 359), (884, 359), (873, 428), (824, 428)], fill=(188, 108, 77))
        a.polygon([(858, 360), (884, 360), (873, 428), (852, 428)], fill=(151, 83, 64, 155))
        a.polygon([(826, 366), (840, 366), (837, 421), (828, 421)], fill=(228, 149, 108, 110))
        a.rrect((803, 346, 893, 367), radius=6, fill=(208, 124, 88))
        a.rect((811, 349, 882, 354), fill=(239, 166, 124, 115))
        a.ellipse((814, 349, 882, 362), fill=(66, 47, 36))
        a.arc((811, 356, 885, 369), 10, 170, fill=(119, 69, 51, 155), width=1.5)
        # ceramic wall plaque on the wall to the right of the plant (subtle)
        a.rrect((667, 242, 726, 300), radius=9, outline=(169, 127, 93, 115), width=2.0)
        a.line([(680, 286), (699, 260), (712, 277)], fill=(125, 144, 108, 135), width=2.0)
        return img

    def _draw_plant(self, a: Art, t: float) -> None:
        bx, by = 848.0, 353.0
        for sx, sy, length, width, deg, col, ph in self.leaf_specs:
            ang = math.radians(deg) + 0.052 * math.sin(t * 1.08 + ph) + 0.018 * math.sin(t * 2.15 + ph * 1.7)
            dx, dy = math.cos(ang), math.sin(ang)
            base_x, base_y = sx, sy
            # slightly curving stem
            bend = 6.0 * math.sin(ph + t * 0.45)
            ctrl = (base_x + dx * length * 0.5 - dy * bend, base_y + dy * length * 0.5 + dx * bend)
            stem = [(lerp(lerp(base_x, ctrl[0], u), lerp(ctrl[0], base_x + dx * length * 0.70, u), u),
                     lerp(lerp(base_y, ctrl[1], u), lerp(ctrl[1], base_y + dy * length * 0.70, u), u))
                    for u in [k / 7 for k in range(8)]]
            a.line(stem, fill=mixc(col, (35, 76, 60), 0.48), width=2.0)
            cx = base_x + dx * length * 0.60 - dy * bend * 0.45
            cy = base_y + dy * length * 0.60 + dx * bend * 0.45
            pts = leaf_polygon(cx, cy, length, width, ang)
            a.polygon(pts, fill=col)
            # two-tone leaf: sun-warmed half + fine central vein
            highlight = mixc(col, (164, 183, 102), 0.30)
            a.polygon([(cx + dx * length * 0.49, cy + dy * length * 0.49),
                       (cx + dx * length * 0.12 - dy * width * 0.43, cy + dy * length * 0.12 + dx * width * 0.43),
                       (cx - dx * length * 0.17 - dy * width * 0.34, cy - dy * length * 0.17 + dx * width * 0.34),
                       (cx - dx * length * 0.30, cy - dy * length * 0.30)],
                      fill=rgba(highlight, 130))
            a.line([(cx - dx * length * 0.39, cy - dy * length * 0.39),
                    (cx + dx * length * 0.47, cy + dy * length * 0.47)],
                   fill=(210, 225, 166, 120), width=1.1)
            for s in (-0.22, 0.03, 0.23):
                vx = cx + dx * length * s
                vy = cy + dy * length * s
                a.line([(vx, vy), (vx + dx * 13 - dy * 8, vy + dy * 13 + dx * 8)],
                       fill=(215, 229, 172, 60), width=0.9)
        # a little fresh new shoot at the centre
        sw = 0.03 * math.sin(t * 1.3)
        a.line([(848, 353), (846 + 8 * sw, 329), (843 + 14 * sw, 314)], fill=(83, 139, 89), width=2.0)
        a.polygon(leaf_polygon(842 + 15 * sw, 311, 28, 12, -1.88 + sw), fill=(110, 158, 96))

    def _draw_steam(self, img: Image.Image, t: float) -> None:
        mw, mh = int(round(self.steam_w * SS)), int(round(self.steam_h * SS))
        sm = Image.new("L", (mw, mh), 0)
        sd = ImageDraw.Draw(sm)
        ox, oy = self.steam_x, self.steam_y
        for j, (sx, height, phase, speed) in enumerate(((706, 151, 0.0, 1.15), (727, 168, 1.8, 1.05),
                                                         (748, 146, 3.6, 1.22))):
            pts = []
            for i in range(26):
                u = i / 25.0
                yy = 365 - u * height - 4.0 * j
                xx = sx + (8.0 + 15.0 * u) * math.sin(u * 6.8 - t * speed * 2.0 + phase) + 4.0 * math.sin(t * 0.7 + j)
                pts.append((xx, yy))
            for i, (px, py) in enumerate(pts):
                u = i / 25.0
                env = (math.sin(math.pi * u) ** 0.65) * (0.82 + 0.18 * math.sin(t * 1.4 + j * 2.1 + u * 4))
                rr = (2.2 + 4.0 * math.sin(math.pi * u)) * (0.8 + 0.2 * math.sin(t * 1.1 + j))
                alpha = int(clamp(120 * env, 0, 255))
                if alpha <= 1:
                    continue
                lx, ly = (px - ox) * SS, (py - oy) * SS
                rr2 = rr * SS
                sd.ellipse((lx - rr2, ly - rr2, lx + rr2, ly + rr2), fill=alpha)
                if i > 0:
                    qx, qy = (pts[i - 1][0] - ox) * SS, (pts[i - 1][1] - oy) * SS
                    w = max(1, int(round(rr * 0.98 * SS)))
                    sd.line((qx, qy, lx, ly), fill=int(alpha * 0.68), width=w)
        sm = sm.filter(ImageFilter.GaussianBlur(3.4 * SS))
        img.paste((255, 248, 235), (int(round(ox * SS)), int(round(oy * SS))), sm)

    def render(self, t: float) -> Image.Image:
        img = self.base.copy()
        # moving window light wedge across the desk
        a = Art(img)
        wob = 5.0 * math.sin(t * 0.32 + 0.4)
        beam = [(78, 292), (326, 86), (918, 463), (874, 540), (468, 540), (318, 392)]
        a.polygon([(x + wob * (i / 5.0), y) for i, (x, y) in enumerate(beam)],
                  fill=(255, 235, 194, int(17 + 5 * math.sin(t * 0.62 + 0.8))))
        a.polygon([(146, 294), (352, 128), (772, 452), (708, 458), (332, 304)],
                  fill=(255, 241, 207, 13))
        self._draw_plant(a, t)
        self._draw_steam(img, t)
        # drifting dust motes in the sunlight
        a = Art(img)
        for x0, y0, size, ph, spd, amp_x, amp_y in self.motes:
            x = x0 + amp_x * math.sin(t * 0.33 * spd + ph)
            y = y0 + amp_y * math.sin(t * 0.42 * spd + ph * 1.7) - t * 1.4
            twinkle = 0.5 + 0.5 * math.sin(t * 1.65 * spd + ph * 2.3)
            alpha = int(24 + 78 * twinkle)
            a.circle(x, y, size * (0.8 + 0.3 * twinkle), fill=(255, 243, 205, alpha))
            if size > 1.6 and twinkle > 0.6:
                a.circle(x, y, size * 2.5, fill=(255, 238, 188, int(alpha * 0.16)))
        return finish_frame(img)


# ===========================================================================
# 3. RAINY STREET — night rain, glowing storefronts, neon, umbrellas, puddles
# ===========================================================================

def draw_umbrella_person(a: Art, cx: float, ground_y: float, s: float,
                         canopy: Sequence[int], canopy2: Sequence[int],
                         coat: Sequence[int], skin: Sequence[int],
                         phase: float, t: float, drift: float,
                         trousers: Sequence[int] = (19, 26, 49)) -> None:
    """One stylised pedestrian: body, head, shaft, seamed dome umbrella."""
    x = cx + drift * (t - 4.0) + 3.0 * math.sin(t * 0.35 + phase)
    gy = ground_y + 1.5 * s * math.sin(t * 2.3 + phase)
    leg_sw = 3.0 * s * math.sin(t * 2.3 + phase * 1.4)
    # legs and shoes
    a.line([(x - 8 * s, gy - 44 * s), (x - 11 * s - leg_sw, gy - 2 * s)], fill=trousers, width=8 * s)
    a.line([(x + 8 * s, gy - 44 * s), (x + 12 * s + leg_sw, gy - 2 * s)], fill=trousers, width=8 * s)
    a.ellipse((x - 20 * s - leg_sw, gy - 5 * s, x - 3 * s - leg_sw, gy + 2 * s), fill=(12, 17, 33))
    a.ellipse((x + 5 * s + leg_sw, gy - 5 * s, x + 23 * s + leg_sw, gy + 2 * s), fill=(12, 17, 33))
    # dark coat silhouette
    coat_dark = mixc(coat, (11, 16, 35), 0.35)
    coat_light = mixc(coat, (160, 158, 190), 0.28)
    body = [(x - 21 * s, gy - 107 * s), (x + 20 * s, gy - 107 * s),
            (x + 27 * s, gy - 88 * s), (x + 27 * s, gy - 43 * s),
            (x - 27 * s, gy - 43 * s), (x - 28 * s, gy - 88 * s)]
    a.polygon(body, fill=coat)
    a.polygon([(x - 26 * s, gy - 88 * s), (x - 27 * s, gy - 43 * s),
               (x - 7 * s, gy - 43 * s), (x - 11 * s, gy - 106 * s)],
              fill=rgba(coat_dark, 135))
    a.line([(x - 21 * s, gy - 102 * s), (x - 1 * s, gy - 106 * s)], fill=rgba(coat_light, 135), width=1.8 * s)
    a.line([(x - 26 * s, gy - 72 * s), (x + 26 * s, gy - 72 * s)], fill=rgba(coat_dark, 175), width=2.2 * s)
    # scarf / collar
    collar = mixc(canopy, (239, 226, 207), 0.32)
    a.rrect((x - 15 * s, gy - 111 * s, x + 16 * s, gy - 101 * s), radius=4 * s, fill=collar)
    # arm and hand reaching to the umbrella shaft
    a.line([(x + 17 * s, gy - 96 * s), (x + 27 * s, gy - 79 * s), (x + 22 * s, gy - 75 * s)],
           fill=coat_dark, width=8 * s)
    hand_x, hand_y = x + 22 * s, gy - 75 * s
    # hood / head
    a.circle(x, gy - 123 * s, 13.5 * s, fill=coat_dark)
    a.circle(x + 2 * s, gy - 121 * s, 10.0 * s, fill=skin)
    a.pieslice((x - 13 * s, gy - 136 * s, x + 15 * s, gy - 112 * s), 188, 325, fill=coat_dark)
    a.circle(x + 6 * s, gy - 122 * s, 1.2 * s, fill=(47, 35, 42))
    a.circle(hand_x, hand_y, 5.0 * s, fill=skin)

    # umbrella shaft with curved crook at the hand
    apex_x = x + 5 * s
    rim_y = gy - 174 * s
    ry = 44.0 * s
    rx = 66.0 * s
    cy = rim_y
    apex_y = cy - ry
    a.line([(hand_x, hand_y + 8 * s), (hand_x, hand_y), (hand_x - 2 * s, hand_y - 5 * s),
            (hand_x - 8 * s, hand_y - 8 * s)], fill=(160, 164, 185), width=2.5 * s)
    a.line([(hand_x, hand_y - 5 * s), (apex_x, apex_y + 14 * s)], fill=(182, 185, 204), width=2.6 * s)
    # tilted a touch for a relaxed silhouette
    tilt = 0.05 * math.sin(t * 0.8 + phase)
    cen_x = apex_x + tilt * ry
    # build dome panels
    n_panels = 4
    th0, th1 = math.pi, math.tau
    for i in range(n_panels):
        ta = th0 + (th1 - th0) * i / n_panels
        tb = th0 + (th1 - th0) * (i + 1) / n_panels
        arc = []
        for k in range(10):
            th = lerp(ta, tb, k / 9.0)
            arc.append((cen_x + rx * math.cos(th), cy + ry * math.sin(th)))
        col = canopy if i % 2 == 0 else canopy2
        a.polygon([(apex_x, apex_y)] + arc, fill=col)
    # soft light catching the upper-left curve
    a.arc((cen_x - rx * 0.88, apex_y + 2 * s, cen_x + rx * 0.88, cy + ry * 0.88), 198, 255,
          fill=rgba(mixc(canopy2, (255, 244, 220), 0.5), 135), width=2.6 * s)
    # scalloped valance
    panel_w = 2 * rx / n_panels
    for i in range(n_panels):
        x0 = cen_x - rx + i * panel_w
        col = canopy if i % 2 == 0 else canopy2
        a.chord((x0 - panel_w * 0.08, cy - 3 * s, x0 + panel_w * 1.08, cy + 12 * s), 0, 180, fill=col)
    # ribs and cap
    for i in range(n_panels + 1):
        th = th0 + (th1 - th0) * i / n_panels
        ex, ey = cen_x + rx * math.cos(th), cy + ry * math.sin(th)
        a.line([(apex_x, apex_y), (ex, ey)], fill=rgba(mixc(canopy, (15, 20, 40), 0.5), 115), width=1.4 * s)
    a.line([(cen_x - rx, cy), (cen_x + rx, cy)], fill=rgba(mixc(canopy, (15, 20, 40), 0.48), 165), width=2.0 * s)
    a.line([(apex_x, apex_y), (apex_x, apex_y - 9 * s)], fill=(192, 192, 206), width=2.4 * s)
    a.circle(apex_x, apex_y - 10 * s, 2.8 * s, fill=(220, 210, 190))


class RainyStreet:
    def __init__(self):
        rng = random.Random(3301)
        self.rain = []
        for _ in range(175):
            self.rain.append((rng.uniform(-40, W + 40), rng.uniform(0, 650),
                              rng.uniform(360, 560), rng.uniform(15, 36),
                              rng.uniform(0.10, 0.17), rng.uniform(35, 82), rng.uniform(0.8, 1.5)))
        for _ in range(22):
            self.rain.append((rng.uniform(-40, W + 40), rng.uniform(0, 650),
                              rng.uniform(630, 820), rng.uniform(42, 72),
                              rng.uniform(0.12, 0.18), rng.uniform(65, 108), rng.uniform(1.6, 2.3)))
        self.ripples = []
        centers = [(465, 379), (423, 397), (571, 392), (367, 432), (515, 437), (652, 443),
                   (255, 470), (422, 493), (588, 475), (737, 481), (174, 514), (500, 522),
                   (824, 511), (330, 405), (607, 414), (863, 459), (95, 487), (688, 515)]
        for i, (x, y) in enumerate(centers):
            self.ripples.append((x + rng.uniform(-15, 15), y + rng.uniform(-5, 5),
                                 rng.uniform(1.15, 1.9), rng.uniform(0, 2.0), rng.uniform(7, 16)))

        # wavy reflection bars on the wet road
        self.refl = []
        colors_left = [(255, 174, 93), (255, 193, 111), (255, 153, 82), (80, 211, 223)]
        for i in range(9):
            self.refl.append((rng.uniform(72, 292), rng.uniform(350, 384), rng.uniform(458, 538),
                              rng.uniform(9, 22), rng.choice(colors_left), rng.uniform(25, 48),
                              rng.uniform(0, 6.28), rng.uniform(6, 15), rng.uniform(1.6, 2.8)))
        colors_right = [(246, 105, 170), (244, 123, 190), (92, 216, 226), (120, 132, 235)]
        for i in range(9):
            self.refl.append((rng.uniform(714, 924), rng.uniform(350, 386), rng.uniform(450, 538),
                              rng.uniform(9, 22), rng.choice(colors_right), rng.uniform(24, 48),
                              rng.uniform(0, 6.28), rng.uniform(6, 16), rng.uniform(1.6, 2.8)))
        for i in range(5):
            self.refl.append((rng.uniform(388, 650), rng.uniform(332, 352), rng.uniform(388, 443),
                              rng.uniform(7, 15), (255, 196, 110), rng.uniform(21, 36),
                              rng.uniform(0, 6.28), rng.uniform(3, 8), rng.uniform(1.4, 2.2)))
        # (cx, ground_y, scale, canopy, canopy2, coat, skin, phase, drift)
        self.umbrellas = [
            (342, 404, 0.62, (205, 89, 95), (160, 63, 86), (39, 48, 84), (210, 157, 127), 4.1, 5.0),
            (811, 446, 0.64, (79, 67, 125), (110, 88, 159), (26, 44, 69), (198, 147, 124), 5.1, -3.0),
            (470, 492, 0.86, (240, 176, 61), (207, 138, 50), (31, 90, 96), (218, 164, 131), 1.5, 8.0),
            (701, 500, 0.94, (28, 103, 109), (43, 130, 126), (76, 46, 73), (206, 152, 125), 2.7, -4.0),
            (225, 510, 1.00, (114, 45, 92), (158, 67, 113), (52, 49, 84), (219, 165, 132), 0.2, 3.0),
        ]
        # string lights along a sagging wire
        self.wire_pts = []
        p0, p1, p2 = (294.0, 92.0), (480.0, 178.0), (668.0, 94.0)
        for k in range(31):
            u = k / 30.0
            self.wire_pts.append(((1 - u) ** 2 * p0[0] + 2 * (1 - u) * u * p1[0] + u ** 2 * p2[0],
                                  (1 - u) ** 2 * p0[1] + 2 * (1 - u) * u * p1[1] + u ** 2 * p2[1]))
        self.bulbs = []
        bcols = [(255, 194, 101), (255, 131, 150), (132, 225, 231), (255, 215, 134)]
        for i, u in enumerate((0.09, 0.22, 0.35, 0.50, 0.65, 0.78, 0.91)):
            x = (1 - u) ** 2 * p0[0] + 2 * (1 - u) * u * p1[0] + u ** 2 * p2[0]
            y = (1 - u) ** 2 * p0[1] + 2 * (1 - u) * u * p1[1] + u ** 2 * p2[1]
            self.bulbs.append((x, y + 8, bcols[i % len(bcols)], i * 0.8))
        self.base = self._build_base()

    def _build_base(self) -> Image.Image:
        img = new_frame([(0.0, (7, 12, 35)), (0.34, (15, 22, 55)), (0.56, (35, 34, 77)),
                         (0.72, (25, 28, 58)), (1.0, (10, 15, 34))])
        a = Art(img)
        # overcast, faint city haze in the vanishing gap
        draw_glow(img, 505, 260, 260, 190, (92, 76, 132), strength=64, power=1.8)
        a = Art(img)

        # ----- distant centre blocks -----
        center_blocks = [(-2, 404, 46, 286, 329), (0, 440, 42, 248, 329), (0, 477, 38, 264, 329),
                         (0, 511, 42, 227, 329), (0, 547, 48, 280, 329)]
        cb = [(404, 286, 46, 329), (440, 248, 42, 329), (477, 264, 38, 329),
              (511, 227, 42, 329), (547, 280, 48, 329), (588, 255, 18, 329)]
        crng = random.Random(451)
        for x, top, w, base in cb:
            col = mixc((25, 30, 65), (40, 37, 78), crng.random())
            a.rect((x, top, x + w, base), fill=col)
            a.line([(x, top + 2), (x + w, top + 2)], fill=(110, 96, 137, 65), width=1.2)
            for yy in range(int(top) + 9, base - 8, 12):
                for xx in range(int(x) + 5, int(x + w) - 4, 9):
                    if crng.random() < 0.52:
                        colw = crng.choice([(255, 203, 118), (245, 164, 99), (137, 213, 230)])
                        a.rect((xx, yy, xx + 3, yy + 4), fill=rgba(colw, crng.randint(130, 225)))

        # ----- big flanking facades -----
        left_c = (25, 28, 59)
        right_c = (22, 25, 56)
        a.rect((-10, 0, 314, 366), fill=left_c)
        a.rect((686, 0, 975, 366), fill=right_c)
        # facade tones / pilasters
        a.rect((-10, 0, 28, 360), fill=(18, 22, 48))
        a.rect((274, 0, 314, 360), fill=(18, 22, 49))
        a.rect((686, 0, 719, 360), fill=(17, 21, 47))
        a.rect((932, 0, 975, 366), fill=(16, 20, 44))
        for xx in (28, 274, 719, 932):
            a.line([(xx, 0), (xx, 350)], fill=(99, 85, 137, 50), width=1.2)
        # narrow mid buildings receding to the vanishing point
        a.rect((305, 94, 402, 336), fill=(19, 23, 52))
        a.rect((596, 103, 696, 336), fill=(19, 22, 51))
        for x0, x1, top in ((305, 402, 94), (596, 696, 103)):
            a.line([(x0, top), (x1, top)], fill=(107, 95, 149, 80), width=1.5)
            a.rect((x0, top + 8, x1, top + 16), fill=(35, 37, 72))
        for i, (x, y, ww, hh, col) in enumerate([
            (323, 127, 14, 19, (228, 170, 105)), (363, 155, 13, 18, (50, 80, 110)),
            (326, 192, 14, 19, (75, 102, 134)), (366, 234, 13, 17, (227, 155, 98)),
            (626, 137, 14, 19, (52, 82, 113)), (667, 174, 13, 18, (241, 175, 106)),
            (630, 221, 14, 18, (77, 105, 136)), (668, 260, 12, 16, (226, 143, 97)),
        ]):
            a.rect((x - 2, y - 2, x + ww + 2, y + hh + 2), fill=(14, 18, 39))
            a.rect((x, y, x + ww, y + hh), fill=rgba(col, 210))
            a.line([(x + ww / 2, y), (x + ww / 2, y + hh)], fill=(16, 20, 41, 180), width=1.4)

        # ----- left apartment windows -----
        lboxes = [(43, 42, 94, 104), (123, 42, 174, 104), (202, 42, 253, 104),
                  (43, 119, 94, 181), (123, 119, 174, 181), (202, 119, 253, 181)]
        lcols = [(230, 163, 95), (24, 45, 78), (91, 144, 165), (27, 45, 78),
                 (211, 132, 80), (28, 45, 75)]
        for i, ((x0, y0, x1, y1), col) in enumerate(zip(lboxes, lcols)):
            a.rrect((x0 - 4, y0 - 4, x1 + 4, y1 + 4), radius=3, fill=(14, 18, 39))
            a.rect((x0, y0, x1, y1), fill=col)
            # dim curtain shapes in lit rooms
            if i in (0, 4, 2):
                a.polygon([(x0, y0), (x0 + 16, y0), (x0 + 8, y1), (x0, y1)],
                          fill=rgba(mixc(col, (40, 32, 59), 0.45), 130))
                a.polygon([(x1 - 13, y0), (x1, y0), (x1, y1), (x1 - 6, y1)],
                          fill=rgba(mixc(col, (40, 32, 59), 0.45), 130))
                a.line([(x0, y0 + 38), (x1, y0 + 38)], fill=(20, 24, 46, 155), width=1.6)
            a.line([(x0 + (x1 - x0) / 2, y0), (x0 + (x1 - x0) / 2, y1)], fill=(14, 19, 40, 215), width=2.4)
            a.line([(x0, y0 + 25), (x1, y0 + 25)], fill=(14, 19, 40, 190), width=1.8)
            a.rect((x0 - 6, y1 + 4, x1 + 6, y1 + 7), fill=(63, 62, 91))

        # ----- right apartment windows -----
        rboxes = [(722, 47, 770, 110), (792, 47, 840, 110), (861, 47, 909, 110),
                  (722, 122, 770, 185), (792, 122, 840, 185), (861, 122, 909, 185)]
        rcols = [(87, 144, 165), (24, 45, 77), (216, 149, 103), (31, 44, 75),
                 (191, 113, 121), (27, 45, 78)]
        for i, ((x0, y0, x1, y1), col) in enumerate(zip(rboxes, rcols)):
            a.rrect((x0 - 4, y0 - 4, x1 + 4, y1 + 4), radius=3, fill=(13, 17, 38))
            a.rect((x0, y0, x1, y1), fill=col)
            if i in (0, 2, 4):
                a.polygon([(x0, y0), (x0 + 16, y0), (x0 + 8, y1), (x0, y1)],
                          fill=rgba(mixc(col, (38, 30, 55), 0.42), 130))
                a.polygon([(x1 - 14, y0), (x1, y0), (x1, y1), (x1 - 6, y1)],
                          fill=rgba(mixc(col, (38, 30, 55), 0.42), 130))
            a.line([(x0 + (x1 - x0) / 2, y0), (x0 + (x1 - x0) / 2, y1)], fill=(13, 18, 38, 205), width=2.4)
            a.line([(x0, y0 + 25), (x1, y0 + 25)], fill=(13, 18, 38, 185), width=1.8)
            a.rect((x0 - 6, y1 + 4, x1 + 6, y1 + 7), fill=(61, 58, 90))

        # ----- left storefront sign backing, awning, glowing window -----
        a.rrect((93, 187, 231, 222), radius=6, fill=(10, 16, 37), outline=(55, 64, 97, 185), width=2.0)
        aw_x0, aw_x1, aw_top, aw_y = 18.0, 290.0, 221.0, 242.0
        nstrip = 11
        sw = (aw_x1 - aw_x0) / nstrip
        for i in range(nstrip):
            c = (35, 107, 113) if i % 2 == 0 else (218, 196, 157)
            a.rect((aw_x0 + i * sw, aw_top, aw_x0 + (i + 1) * sw + 1, aw_y), fill=c)
            a.chord((aw_x0 + i * sw - 1, aw_y - 6, aw_x0 + (i + 1) * sw + 1, aw_y + 13), 0, 180, fill=c)
        a.line([(aw_x0, aw_top + 1.5), (aw_x1, aw_top + 1.5)], fill=(246, 226, 186, 85), width=1.5)
        a.polygon([(aw_x0, aw_top), (aw_x1, aw_top), (aw_x1 + 4, aw_top + 7), (aw_x0 - 4, aw_top + 7)],
                  fill=(20, 28, 48, 90))
        a.rrect((17, 248, 293, 347), radius=5, fill=(16, 22, 46))
        a.rrect((20, 251, 290, 345), radius=3, fill=(77, 48, 45))
        lw = gradient_panel([(0.0, (255, 211, 144)), (0.40, (246, 180, 108)),
                             (0.80, (215, 139, 88)), (1.0, (168, 98, 74))], 262, 86)
        la = Art(lw)
        # pendant lamp
        draw_glow(lw, 49, 17, 48, 44, (255, 239, 185), strength=125, power=2.0)
        la.line([(49, 0), (49, 14)], fill=(68, 44, 41), width=2.0)
        la.pieslice((34, 10, 64, 32), 0, 180, fill=(113, 65, 51))
        la.ellipse((26, 30, 72, 43), fill=(255, 242, 188, 210))
        # shelves and little vessels
        for yy in (36, 59, 78):
            la.rect((8, yy, 254, yy + 3), fill=(110, 68, 52, 190))
            la.line([(8, yy), (254, yy)], fill=(255, 222, 164, 105), width=1.0)
        for xx, hh, ww, col in ((22, 12, 10, (61, 95, 97)), (39, 9, 14, (171, 91, 62)),
                                (71, 14, 12, (101, 73, 65)), (98, 10, 16, (67, 111, 111)),
                                (137, 14, 11, (134, 80, 58)), (164, 10, 16, (77, 98, 103)),
                                (202, 13, 12, (157, 94, 62))):
            la.rrect((xx, 36 - hh, xx + ww, 36), radius=2, fill=col)
            la.rect((xx + 1.5, 36 - hh - 2, xx + ww - 1.5, 36 - hh), fill=mixc(col, (230, 198, 150), 0.28))
        for xx, ww, col in ((25, 24, (124, 82, 66)), (57, 19, (58, 92, 98)), (91, 26, (148, 95, 67)),
                            (130, 21, (71, 94, 104)), (161, 25, (136, 88, 67)),
                            (200, 23, (74, 105, 108))):
            la.rrect((xx, 48, xx + ww, 59), radius=3, fill=col)
        la.rect((8, 72, 254, 79), fill=(129, 77, 56, 190))
        la.rect((8, 79, 254, 86), fill=(92, 57, 52, 205))
        # hanging wares / jars
        for xx in (115, 123, 131, 179, 187, 195, 225):
            la.line([(xx, 39), (xx, 44)], fill=(95, 65, 56), width=1.2)
            la.circle(xx, 47, 2.4, fill=(92, 63, 56))
        # glass reflections and mullions
        la.polygon([(18, 86), (64, 0), (80, 0), (34, 86)], fill=(253, 242, 220, 24))
        la.polygon([(105, 86), (151, 0), (158, 0), (112, 86)], fill=(253, 242, 220, 16))
        a.paste(lw, 24, 255, rounded_mask(262, 86, 2))
        a.rect((112, 252, 118, 343), fill=(30, 31, 51))
        a.rect((199, 252, 205, 343), fill=(30, 31, 51))
        a.rect((22, 302, 288, 306), fill=(59, 44, 47, 215))
        a.rrect((17, 340, 293, 349), radius=2, fill=(21, 27, 50))
        a.line([(22, 340), (288, 340)], fill=(118, 94, 100, 155), width=1.3)
        # step / threshold
        a.rect((8, 348, 301, 360), fill=(23, 27, 51))
        a.line([(10, 348), (299, 348)], fill=(112, 96, 125, 95), width=1.5)

        # ----- right storefront sign backing, awning, glowing window -----
        a.rrect((760, 127, 928, 199), radius=7, fill=(11, 15, 39),
                outline=(81, 51, 105, 210), width=2.0)
        aw_x0, aw_x1, aw_top, aw_y = 699.0, 953.0, 218.0, 241.0
        nstrip = 9
        sw = (aw_x1 - aw_x0) / nstrip
        for i in range(nstrip):
            c = (203, 80, 137) if i % 2 == 0 else (51, 36, 83)
            a.rect((aw_x0 + i * sw, aw_top, aw_x0 + (i + 1) * sw + 1, aw_y), fill=c)
            a.chord((aw_x0 + i * sw - 1, aw_y - 6, aw_x0 + (i + 1) * sw + 1, aw_y + 14), 0, 180, fill=c)
        a.line([(aw_x0, aw_top + 1.5), (aw_x1, aw_top + 1.5)], fill=(255, 184, 215, 85), width=1.5)
        a.rrect((702, 247, 951, 348), radius=5, fill=(16, 22, 47))
        a.rrect((706, 250, 947, 345), radius=3, fill=(52, 43, 92))
        rw = gradient_panel([(0.0, (187, 108, 179)), (0.36, (117, 103, 190)),
                             (0.72, (61, 102, 165)), (1.0, (36, 70, 125))], 238, 92)
        ra = Art(rw)
        draw_glow(rw, 118, 14, 118, 74, (250, 175, 228), strength=72, power=1.9)
        # three pendant bulbs inside the window
        for bx, by, br, bc in ((44, 20, 6, (255, 237, 190)), (121, 16, 7, (255, 236, 201)),
                                (191, 22, 6, (255, 228, 185))):
            ra.line([(bx, 0), (bx, by - br)], fill=(48, 38, 71), width=1.4)
            draw_glow(rw, bx, by, 34, 34, bc, strength=120, power=2.1)
            ra.circle(bx, by, br, fill=bc)
            ra.arc((bx - 8, by - 10, bx + 8, by + 5), 200, 340, fill=(80, 57, 79), width=2.2)
        # display plinth and bottles / boxes
        ra.rect((0, 70, 238, 92), fill=(32, 37, 76, 210))
        ra.rect((0, 68, 238, 72), fill=(220, 170, 217, 110))
        for xx, ww, hh, col in ((22, 13, 32, (36, 65, 104)), (39, 11, 24, (228, 146, 130)),
                                (57, 14, 38, (39, 79, 103)), (78, 10, 22, (165, 116, 179)),
                                (99, 13, 29, (42, 67, 113)), (146, 12, 35, (236, 151, 155)),
                                (165, 14, 28, (68, 82, 140)), (187, 12, 36, (81, 118, 146)),
                                (208, 11, 23, (182, 129, 181))):
            ra.rrect((xx, 68 - hh, xx + ww, 68), radius=2, fill=col)
            ra.rect((xx + ww / 2 - 2, 68 - hh - 5, xx + ww / 2 + 2, 68 - hh + 1),
                    fill=mixc(col, (243, 219, 209), 0.33))
        ra.line([(8, 44), (228, 44)], fill=(217, 167, 218, 90), width=1.4)
        for xx in (34, 67, 101, 156, 190, 220):
            ra.line([(xx, 44), (xx, 53)], fill=(232, 183, 224, 95), width=1.2)
            ra.polygon(leaf_polygon(xx, 57, 12, 5, 1.25), fill=(92, 127, 144, 185))
        # glass sheen
        ra.polygon([(12, 92), (68, 0), (86, 0), (30, 92)], fill=(255, 242, 255, 25))
        ra.polygon([(128, 92), (184, 0), (192, 0), (136, 92)], fill=(255, 242, 255, 16))
        a.paste(rw, 708, 251, rounded_mask(238, 92, 2))
        a.rect((792, 251, 798, 344), fill=(30, 29, 55))
        a.rect((867, 251, 873, 344), fill=(30, 29, 55))
        a.rect((707, 302, 946, 305), fill=(49, 41, 81, 220))
        a.rrect((702, 340, 951, 350), radius=2, fill=(22, 26, 51))
        a.line([(707, 340), (947, 340)], fill=(121, 95, 134, 140), width=1.3)
        a.rect((690, 350, 966, 362), fill=(22, 26, 51))
        a.line([(692, 350), (965, 350)], fill=(115, 98, 140, 95), width=1.5)

        # ----- sidewalk and wet road -----
        sidewalk = [(0, 358), (311, 358), (402, 329), (598, 329), (690, 358), (960, 358),
                    (960, 540), (0, 540)]
        a.polygon(sidewalk, fill=(28, 32, 57))
        # light spilling from the shops onto the wet pavement
        draw_glow(img, 152, 369, 225, 58, (252, 176, 101), strength=68, power=1.75)
        draw_glow(img, 830, 369, 200, 58, (238, 108, 174), strength=56, power=1.8)
        a = Art(img)
        # paving joints, fanning loosely toward the curb
        for xx, y_top in ((50, 370), (140, 361), (232, 355), (332, 349)):
            xb = xx + (xx - 480) * 0.46
            a.line([(xx, y_top), (xb, 540)], fill=(130, 120, 157, 24), width=1.2)
        for yy, x0, x1 in ((398, 290, 420), (425, 240, 395), (455, 200, 360)):
            a.line([(0, yy + 15), (x0 + 45, yy), (x1, yy - 6)], fill=(130, 120, 157, 20), width=1.2)
        for yy, x0, x1 in ((398, 590, 666), (425, 600, 720), (455, 604, 760)):
            a.line([(x0 - 40, yy - 5), (x1 - 30, yy), (960, yy + 14)], fill=(130, 120, 157, 20), width=1.2)
        for xx, y_top in ((558, 353), (651, 364), (770, 377), (862, 392)):
            xb = xx + (xx - 480) * 0.46
            a.line([(xx, y_top), (xb, 540)], fill=(130, 120, 157, 25), width=1.2)

        road = [(438, 326), (558, 326), (949, 540), (11, 540)]
        a.polygon(road, fill=(10, 17, 36))
        a.polygon([(442, 326), (500, 326), (390, 540), (11, 540)], fill=(17, 25, 49, 75))
        a.line([(438, 326), (11, 540)], fill=(132, 125, 166, 110), width=3.2)
        a.line([(558, 326), (949, 540)], fill=(132, 125, 166, 110), width=3.2)
        a.line([(435, 326), (3, 540)], fill=(14, 21, 42), width=5.0)
        a.line([(561, 326), (957, 540)], fill=(14, 21, 42), width=5.0)
        # faint lane dashes towards the vanishing point
        for i in range(6):
            y0 = 335 + i * 33
            u0 = i / 6.7
            x0 = lerp(498, 472, u0)
            y1 = y0 + 12 + i * 3
            a.line([(x0, y0), (x0 - 2, y1)], fill=(178, 168, 197, 45), width=2.0 + i * 0.6)
        # puddles: darker pools with thin light-catching rims
        for box, fillc, rimc in [
            ((268, 481, 515, 519), (13, 25, 50, 130), (112, 152, 188, 75)),
            ((565, 458, 804, 490), (13, 25, 49, 125), (112, 152, 188, 65)),
            ((206, 436, 370, 457), (15, 26, 49, 115), (112, 152, 188, 55)),
        ]:
            a.ellipse(box, fill=fillc)
            a.arc((box[0] + 4, box[1] - 3, box[2] - 4, box[3] - 2), 198, 252, fill=rimc, width=1.4)
        # overhead wire
        a.line(self.wire_pts, fill=(11, 15, 34, 225), width=1.7)
        # subtle wall ground shadow
        a.line([(0, 358), (311, 358), (402, 329)], fill=(9, 13, 31, 185), width=2.3)
        a.line([(598, 329), (690, 358), (960, 358)], fill=(9, 13, 31, 185), width=2.3)
        return img

    def _draw_neon(self, img: Image.Image, a: Art, t: float) -> None:
        flick_l = 0.86 + 0.14 * math.sin(t * 8.4 + 0.3) * math.sin(t * 2.1 + 1.0)
        flick_r = 0.88 + 0.12 * math.sin(t * 12.8 + 1.7) * math.sin(t * 2.6 + 0.4)
        # low-frequency neon dip, kept gentle rather than a hard strobe
        flick_r *= 0.92 + 0.08 * smooth(0.5 + 0.5 * math.sin(t * 1.35 + 0.5))
        cyan = (100, 228, 235)
        pink = (255, 112, 190)
        # left sign: steaming cup
        draw_glow(img, 162, 204, 90, 48, cyan, strength=int(78 * flick_l), power=2.0)
        a = Art(img)
        lc = rgba(cyan, int(170 + 85 * flick_l))
        a.line([(145, 201), (176, 201), (172, 213), (151, 213), (145, 201)], fill=lc, width=2.5)
        a.arc((172, 201, 187, 214), -80, 85, fill=lc, width=2.3)
        a.line([(137, 217), (184, 217)], fill=rgba(cyan, 210), width=2.2)
        for sx, dx, yy in ((151, -3, 192), (160, 2, 190), (169, 3, 193)):
            pts = [(sx + dx * math.sin(u * math.pi * 1.35 + t * 1.6), yy + 8 - u * 8) for u in [0, .25, .5, .75, 1]]
            a.line(pts, fill=rgba(cyan, 175), width=1.7)
        # tiny sparkle on the left sign
        a.line([(210, 198), (210, 210)], fill=rgba(pink, 210), width=1.8)
        a.line([(204, 204), (216, 204)], fill=rgba(pink, 210), width=1.8)

        # right sign: a bowl with three curls of steam and two little stars
        draw_glow(img, 844, 163, 132, 76, pink, strength=int(95 * flick_r), power=2.0)
        draw_glow(img, 844, 164, 86, 50, cyan, strength=int(42 * flick_r), power=2.0)
        a = Art(img)
        a.rrect((769, 136, 920, 191), radius=10, outline=rgba(pink, int(130 + 110 * flick_r)), width=2.4)
        a.rrect((775, 141, 914, 186), radius=7, outline=rgba(cyan, int(130 + 100 * flick_r)), width=1.8)
        a.arc((812, 152, 880, 181), 2, 178, fill=rgba(cyan, int(190 + 60 * flick_r)), width=3.0)
        a.line([(805, 165), (888, 165)], fill=rgba(pink, int(190 + 60 * flick_r)), width=2.8)
        for k, sx in enumerate((824, 844, 864)):
            pts = [(sx + 4.2 * math.sin(u * 2.0 * math.pi + t * 1.5 + k * 1.7), 157 - u * 17)
                   for u in [j / 7 for j in range(8)]]
            a.line(pts, fill=rgba(pink if k == 1 else cyan, 230), width=2.0)
        for cx, cy in ((796, 153), (898, 174), (896, 149)):
            a.line([(cx - 4, cy), (cx + 4, cy)], fill=rgba(cyan, 225), width=1.6)
            a.line([(cx, cy - 4), (cx, cy + 4)], fill=rgba(cyan, 225), width=1.6)

        # warm bulbs along the sagging wire
        for i, (x, y, col, ph) in enumerate(self.bulbs):
            xx = x + 1.3 * math.sin(t * 0.8 + ph)
            yy = y + 1.3 * math.sin(t * 0.9 + ph * 1.3)
            a.line([(x, y - 6), (xx, yy - 3)], fill=(17, 20, 40), width=1.4)
            draw_glow(img, xx, yy + 1, 27, 27, col, strength=52, power=2.1)
            a = Art(img)
            a.circle(xx, yy, 4.2, fill=mixc(col, (255, 247, 220), 0.42))
            a.circle(xx, yy, 1.8, fill=(255, 250, 227, 235))

    def _draw_reflections(self, a: Art, t: float) -> None:
        for cx, y0, y1, w, col, alpha, ph, amp, spd in self.refl:
            y = y0
            while y < y1:
                u = (y - y0) / max(1.0, (y1 - y0))
                # slight convergence toward the centre line of the street
                x = cx + (500 - cx) * 0.16 * (1 - u) + amp * math.sin(y * 0.055 + t * spd + ph) * (0.35 + 0.65 * u)
                ww = w * (0.45 + 0.85 * u) * (0.86 + 0.14 * math.sin(t * 1.3 + ph + y * 0.07))
                al = int(clamp(alpha * (0.32 + 0.68 * u), 0, 255))
                a.line([(x - ww / 2, y), (x + ww / 2, y)], fill=rgba(col, al), width=5.2)
                y += 7.0
        # cool reflected sky sheen in the distance
        draw_glow(a.img, 507, 350, 150, 25, (128, 115, 183), strength=24, power=1.8)

    def _draw_ripples(self, a: Art, t: float) -> None:
        for i, (x, y, period, ph, maxr) in enumerate(self.ripples):
            age = ((t + ph) % period) / period
            rx = 1.5 + age * maxr
            ry = rx * 0.30
            alpha = int((1.0 - age) ** 1.5 * 130)
            if alpha > 3:
                a.ellipse((x - rx, y - ry, x + rx, y + ry), outline=(173, 204, 234, alpha), width=1.2)
            if age > 0.22:
                a2 = (age - 0.22) / 0.78
                rx2 = 1.0 + a2 * maxr * 0.62
                ry2 = rx2 * 0.30
                al2 = int((1.0 - a2) ** 1.5 * 75)
                if al2 > 3:
                    a.ellipse((x - rx2, y - ry2, x + rx2, y + ry2), outline=(173, 204, 234, al2), width=0.9)

    def render(self, t: float) -> Image.Image:
        img = self.base.copy()
        a = Art(img)
        self._draw_neon(img, a, t)
        a = Art(img)
        self._draw_reflections(a, t)
        self._draw_ripples(a, t)
        # pedestrians from far to near
        for cx, gy, s, c1, c2, coat, skin, ph, drift in self.umbrellas:
            draw_umbrella_person(a, cx, gy, s, c1, c2, coat, skin, ph, t, drift)
        # foreground rain streaks, wrapping seamlessly in y
        for x0, y0, speed, length, slant, alpha, wd in self.rain:
            span = H + 130.0
            y = (y0 + t * speed) % span - 70.0
            x = (x0 - y * slant) % (W + 110.0) - 55.0
            a.line([(x, y), (x - length * slant, y + length)], fill=(183, 209, 250, int(alpha)), width=wd)
        # a second sparse layer of very close, soft drops adds depth
        close_rng = random.Random(991)
        for k in range(9):
            x0 = close_rng.uniform(0, W)
            y = (close_rng.uniform(0, 600) + t * close_rng.uniform(760, 900)) % (H + 160) - 80
            x = x0 - y * 0.13
            ln = close_rng.uniform(52, 82)
            a.line([(x, y), (x - ln * 0.13, y + ln)], fill=(199, 222, 255, 26), width=3.0)
        return finish_frame(img)


# ===========================================================================
# 4. SUBWAY TRAIN — carriage interior looking out at passing countryside/town
# ===========================================================================

class SubwayTrain:
    OW, OH = 796.0, 268.0          # visible glass area in design coordinates
    SW, SH = 796.0, 270.0          # outside working canvas (for a little bounce)

    def __init__(self):
        self.win_mask = rounded_mask(self.OW, self.OH, 16)
        self.base = self._build_interior()
        self.sky = self._build_sky()
        self.far_rgb, self.far_mask = self._build_far()
        self.near_rgb, self.near_mask = self._build_near()

    def _build_interior(self) -> Image.Image:
        img = new_frame([(0.0, (35, 61, 71)), (0.48, (29, 52, 61)), (1.0, (20, 38, 47))])
        a = Art(img)
        # ceiling band
        a.rect((0, 0, 960, 46), fill=(24, 44, 53))
        a.line([(0, 46), (960, 46)], fill=(13, 27, 35), width=2.0)
        # overhead fluorescent housing
        a.rrect((176, 9, 784, 29), radius=9, fill=(181, 180, 157))
        a.rrect((188, 13, 772, 25), radius=5, fill=(255, 244, 208))
        draw_glow(img, 480, 20, 345, 36, (255, 235, 183), strength=102, power=1.9)
        a = Art(img)
        # faint side-wall panels
        for yy in (384, 455, 520):
            pass
        for xx in (30, 930):
            a.line([(xx, 44), (xx, 380)], fill=(88, 113, 119, 45), width=1.4)
        # wide window frame: brushed outer lip, shadowed inner gasket
        a.rrect((51, 57, 909, 382), radius=34, fill=(66, 92, 99))
        a.rrect((56, 62, 904, 377), radius=30, fill=(135, 158, 160))
        a.arc((58, 64, 902, 376), 182, 357, fill=(198, 213, 209, 175), width=2.2)
        a.arc((60, 66, 900, 374), 2, 178, fill=(68, 91, 99, 175), width=2.2)
        a.rrect((66, 72, 894, 368), radius=25, fill=(73, 100, 108))
        a.arc((67, 73, 893, 367), 182, 357, fill=(163, 183, 184, 120), width=1.5)
        a.rrect((74, 80, 886, 360), radius=20, fill=(18, 30, 37))
        # frame bolts
        for bx, by in ((63, 77), (897, 77), (63, 362), (897, 362)):
            a.circle(bx, by, 3.2, fill=(172, 188, 188))
            a.arc((bx - 3, by - 3, bx + 3, by + 3), 190, 330, fill=(74, 98, 105), width=1.2)
        a.line([(92, 365), (868, 365)], fill=(113, 141, 143, 72), width=1.2)
        # handrail pipe under the ceiling
        a.line([(120, 54), (840, 54)], fill=(104, 130, 136), width=8.4)
        a.line([(120, 51.5), (840, 51.5)], fill=(194, 208, 206, 175), width=2.2)
        a.circle(120, 54, 5.0, fill=(134, 154, 158))
        a.circle(840, 54, 5.0, fill=(134, 154, 158))
        # ---- upholstered bench ----
        a.polygon([(8, 389), (950, 389), (956, 540), (0, 540)], fill=(65, 39, 41, 75))
        a.rrect((8, 380, 952, 488), radius=27, fill=(151, 80, 63))
        a.rrect((14, 385, 946, 487), radius=23, fill=(157, 86, 66))
        a.arc((15, 386, 945, 486), 182, 359, fill=(215, 135, 96, 115), width=2.5)
        # backrest seams + buttons
        for xx in (322, 648):
            a.line([(xx, 387), (xx, 481)], fill=(103, 55, 53, 200), width=3.2)
            a.line([(xx + 3.5, 387), (xx + 3.5, 481)], fill=(204, 128, 92, 70), width=1.3)
        for xx in (161, 486, 805):
            for yy in (425, 459):
                a.circle(xx, yy, 4.2, fill=(105, 58, 55, 180))
                a.circle(xx - 1, yy - 1, 1.8, fill=(202, 128, 94, 110))
        # subtle headrest sheen on the middle seat
        a.ellipse((380, 398, 590, 470), fill=(237, 160, 113, 22))
        # seat cushion
        a.rrect((2, 464, 958, 568), radius=25, fill=(166, 89, 65))
        a.rrect((10, 467, 950, 505), radius=18, fill=(185, 103, 75))
        a.rrect((15, 473, 945, 489), radius=10, fill=(205, 122, 86, 145))
        a.line([(24, 471), (936, 471)], fill=(235, 159, 114, 110), width=1.8)
        for xx in (322, 648):
            a.line([(xx, 467), (xx, 540)], fill=(103, 55, 54, 215), width=4.2)
            a.line([(xx + 4, 468), (xx + 4, 540)], fill=(211, 131, 95, 70), width=1.4)
        a.line([(10, 504), (950, 504)], fill=(112, 60, 57, 160), width=2.2)
        a.line([(10, 508), (950, 508)], fill=(212, 128, 93, 82), width=1.5)
        # crease marks on cushions
        for x0, x1 in ((48, 246), (360, 600), (694, 900)):
            a.arc((x0, 512, x1, 566), 200, 337, fill=(105, 56, 54, 95), width=1.6)
        # small canvas backpack resting on the right seat
        a.ellipse((811, 472, 885, 491), fill=(73, 42, 43, 80))
        a.arc((835, 408, 860, 438), 185, 355, fill=(103, 131, 132), width=4.2)
        a.rrect((816, 421, 880, 480), radius=19, fill=(35, 73, 80))
        a.rrect((822, 424, 869, 471), radius=15, fill=(46, 88, 93))
        a.rrect((826, 445, 872, 476), radius=11, fill=(33, 68, 77))
        a.line([(830, 445), (868, 445)], fill=(118, 147, 142, 140), width=2.0)
        a.arc((831, 451, 867, 474), 12, 168, fill=(99, 131, 128, 95), width=1.5)
        a.line([(817, 434), (808, 466)], fill=(34, 69, 77), width=4.0)
        a.line([(879, 434), (889, 466)], fill=(32, 65, 74), width=4.0)
        a.circle(850, 439, 3.2, fill=(187, 155, 103))
        # vertical grab poles at the edges
        for px, hi in ((25, True), (939, False)):
            a.rrect((px - 6, 31, px + 6, 520), radius=6, fill=(112, 137, 143))
            a.line([(px - 2.4, 36), (px - 2.4, 514)], fill=(193, 208, 208, 165), width=2.2)
            a.line([(px + 3.2, 38), (px + 3.2, 510)], fill=(66, 91, 99, 155), width=1.8)
            a.circle(px, 31, 7.2, fill=(137, 160, 163))
        return img

    def _build_sky(self) -> Image.Image:
        w, h = int(round(self.SW * SS)), int(round(self.SH * SS))
        sky = _gradient_image([
            (0.0, (112, 168, 188)), (0.32, (178, 213, 206)), (0.60, (248, 226, 184)),
            (0.78, (255, 200, 143)), (1.0, (247, 185, 123)),
        ], w, h)
        draw_sun(sky, 612, 67, 23, 128, core=(255, 244, 196), glow=(255, 213, 150), strength=168)
        a = Art(sky)
        a.circle(612, 67, 22, fill=(255, 243, 193))
        a.circle(605, 60, 15, fill=(255, 251, 223, 135))
        for cx, cy, cw, ch, seed, op in ((32, 34, 222, 42, 71, 0.46), (348, 97, 178, 34, 72, 0.36),
                                         (522, 26, 152, 31, 73, 0.38)):
            m = make_cloud_mask(cw, ch, seed, n=5, blur=4.0, opacity=225, style="wisp")
            paste_cloud(sky, cx, cy, m, (255, 245, 225), op)
        return sky

    def _build_far(self) -> tuple[Image.Image, Image.Image]:
        FW = 1350.0
        lw, lh = int(round(FW * SS)), int(round(self.SH * SS))
        layer = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
        a = Art(layer)
        pts1 = [(x, 157.0 + 18 * math.sin(x * math.tau * 2 / FW + 0.5)
                 + 8 * math.sin(x * math.tau * 5 / FW + 1.4) + 3 * math.sin(x * 0.032))
                for x in range(0, int(FW) + 1, 12)]
        a.polygon([(0, self.SH)] + pts1 + [(FW, self.SH)], fill=(124, 150, 158, 255))
        pts2 = [(x, 183.0 + 14 * math.sin(x * math.tau * 3 / FW + 2.3)
                 + 6 * math.sin(x * math.tau * 6 / FW + 0.8) + 3 * math.sin(x * 0.051 + 1.0))
                for x in range(0, int(FW) + 1, 12)]
        a.polygon([(0, self.SH)] + pts2 + [(FW, self.SH)], fill=(105, 136, 131, 255))
        # soft ridge-top highlights (opaque blended colours on the RGBA layer)
        a.line(pts1, fill=(151, 172, 169, 255), width=1.3)
        a.line(pts2, fill=(127, 152, 141, 255), width=1.2)
        # tiny far copses
        rng = random.Random(808)
        for _ in range(22):
            x = rng.uniform(0, FW)
            by = 186 + 6 * math.sin(x * 0.04) + rng.uniform(-2, 6)
            a.ellipse((x - rng.uniform(12, 26), by - rng.uniform(9, 18), x + rng.uniform(12, 24), by + 5),
                      fill=(88, 125, 122, 255))
        return layer.convert("RGB"), layer.getchannel("A")

    @staticmethod
    def _tree(a: Art, x: float, base: float, s: float, seed: int) -> None:
        rng = random.Random(seed)
        trunk = (92, 69, 53)
        dark = rng.choice([(49, 102, 82), (57, 111, 82), (43, 95, 81)])
        light = mixc(dark, (146, 173, 100), 0.32)
        a.rect((x - 2.4 * s, base - 21 * s, x + 2.4 * s, base), fill=trunk)
        a.line([(x + 0.5 * s, base - 20 * s), (x + 0.5 * s, base)], fill=(134, 101, 72), width=1.0 * s)
        a.circle(x - 10 * s, base - 18 * s, 11 * s, fill=dark)
        a.circle(x + 10 * s, base - 20 * s, 12 * s, fill=dark)
        a.circle(x + 2 * s, base - 30 * s, 15 * s, fill=dark)
        a.circle(x - 6 * s, base - 28 * s, 10 * s, fill=light)
        a.circle(x + 6 * s, base - 31 * s, 10 * s, fill=light)
        a.circle(x + 1 * s, base - 15 * s, 8 * s, fill=light)

    @staticmethod
    def _house(a: Art, x: float, w: float, top: float, base: float, body: Sequence[int],
               roof: Sequence[int], seed: int, lit: Sequence[Sequence[int]] | None = None) -> None:
        rng = random.Random(seed)
        a.rect((x, top, x + w, base), fill=tuple(body) + (255,))
        # roof
        if seed % 2 == 0:
            a.polygon([(x - 6, top + 2), (x + w * 0.5, top - w * 0.28), (x + w + 6, top + 2)],
                      fill=tuple(roof) + (255,))
            a.line([(x + w * 0.5, top - w * 0.28), (x + w * 0.5, top + 2)], fill=tuple(mixc(roof, (255, 225, 190), .25)) + (255,), width=1.2)
        else:
            a.rect((x - 3, top - 5, x + w + 3, top + 2), fill=tuple(roof) + (255,))
            a.line([(x - 3, top - 5), (x + w + 3, top - 5)], fill=tuple(mixc(roof, (235, 220, 205), .25)) + (255,), width=1.2)
        # windows
        cols = max(1, int(w // 24))
        rows = max(1, int((base - top - 14) // 27))
        for r in range(rows):
            for c in range(cols):
                wx = x + (w - cols * 14 - (cols - 1) * 7) / 2 + c * 21
                wy = top + 14 + r * 27
                cw = rng.choice([(95, 137, 158), (95, 137, 158), (255, 214, 141), (173, 116, 95)])
                if lit and rng.random() > 0.25:
                    cw = lit[rng.randrange(len(lit))]
                a.rect((wx, wy, wx + 12, wy + 17), fill=tuple(cw) + (255,))
                a.line([(wx + 6, wy), (wx + 6, wy + 17)], fill=tuple(mixc(cw, (42, 45, 54), .55)) + (255,), width=1.0)
                a.rect((wx - 1.5, wy + 17, wx + 13.5, wy + 19), fill=(110, 92, 79, 255))
        # door
        dx = x + w * 0.5 - 7
        a.rect((dx, base - 27, dx + 14, base), fill=tuple(mixc(body, (55, 48, 48), .48)) + (255,))
        a.circle(dx + 11, base - 13, 1.4, fill=(219, 191, 128, 255))

    def _build_near(self) -> tuple[Image.Image, Image.Image]:
        NW = 2360.0
        lw, lh = int(round(NW * SS)), int(round(self.SH * SS))
        layer = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
        a = Art(layer)
        # rolling field silhouette, then contrasting crop parcels
        def top_y(x: float) -> float:
            return 198.0 + 4.5 * math.sin(x * 0.013 + 0.4) + 2.0 * math.sin(x * 0.037 + 1.8)
        top_pts = [(x, top_y(x)) for x in range(0, int(NW) + 1, 20)]
        a.polygon([(0, self.SH)] + [(x, y) for x, y in top_pts] + [(NW, self.SH)], fill=(128, 157, 93, 255))
        parcels = [(0, 260, (155, 166, 94)), (260, 550, (110, 151, 90)),
                   (550, 790, (167, 160, 88)), (790, 1060, (102, 140, 86)),
                   (1060, 1370, (147, 165, 98)), (1370, 1640, (112, 151, 94)),
                   (1640, 1905, (164, 162, 91)), (1905, 2160, (115, 152, 91)),
                   (2160, 2360, (147, 163, 94))]
        for xa, xb, col in parcels:
            a.polygon([(xa, top_y(xa)), (xb, top_y(xb)), (xb, self.SH), (xa, self.SH)],
                      fill=tuple(col) + (255,))
            # perspective-ish crop rows
            for k in range(3):
                yy = 222 + k * 17
                a.line([(xa + 14, yy), (xb - 14, yy + 2)], fill=tuple(mixc(col, (67, 112, 77), .18)) + (255,), width=1.0)
        # near verge / track-side strip
        a.polygon([(0, 245), (NW, 243), (NW, self.SH), (0, self.SH)], fill=(88, 128, 80, 255))
        a.line([(0, 245), (NW, 243)], fill=(155, 174, 111, 255), width=1.8)
        for x in range(15, int(NW), 33):
            a.line([(x, 251), (x + 8, 256)], fill=(65, 105, 77, 255), width=1.1)
        # tree backdrop scattered across the parcel boundaries
        rng = random.Random(4747)
        for x in range(50, int(NW), 84):
            xx = x + rng.uniform(-28, 28)
            s = rng.uniform(0.55, 0.98)
            base = top_y(xx) + rng.uniform(8, 19)
            self._tree(a, xx, base, s, int(xx * 3 + 7))
        # a narrow dirt lane near the village
        a.polygon([(782, 219), (875, 219), (720, 270), (592, 270)], fill=(192, 169, 119, 255))
        a.polygon([(782, 219), (793, 219), (630, 270), (592, 270)], fill=(215, 189, 137, 255))

        # red barn at the start of the shot
        a.polygon([(325, 228), (334, 176), (446, 174), (460, 228)], fill=(158, 77, 68, 255))
        a.polygon([(321, 177), (386, 136), (451, 174)], fill=(81, 56, 67, 255))
        a.polygon([(386, 136), (451, 174), (447, 182), (386, 145)], fill=(111, 71, 75, 255))
        a.line([(324, 228), (460, 228)], fill=(107, 66, 58, 255), width=2.0)
        a.rect((370, 192, 420, 228), fill=(103, 55, 53, 255))
        a.line([(395, 192), (395, 228)], fill=(209, 181, 145, 255), width=2.0)
        a.line([(370, 192), (420, 228)], fill=(189, 151, 117, 255), width=1.2)
        a.line([(420, 192), (370, 228)], fill=(189, 151, 117, 255), width=1.2)
        for wx, wy in ((339, 189), (433, 191)):
            a.rect((wx, wy, wx + 12, wy + 16), fill=(255, 224, 156, 255))
            a.line([(wx + 6, wy), (wx + 6, wy + 16)], fill=(118, 79, 68, 255), width=1.1)
        a.rect((408, 137, 418, 163), fill=(108, 73, 67, 255))
        # hay bales
        for hx, hy, hr in ((476, 226, 10), (493, 228, 8), (301, 226, 8)):
            a.circle(hx, hy, hr, fill=(198, 160, 86, 255))
            a.arc((hx - hr, hy - hr, hx + hr, hy + hr), 30, 170, fill=(141, 108, 66, 255), width=1.3)
        # fence run beside the barn
        for fx in range(475, 588, 15):
            a.line([(fx, 211), (fx, 229)], fill=(112, 87, 63, 255), width=2.0)
        a.line([(475, 215), (588, 214)], fill=(111, 87, 64, 255), width=1.7)
        a.line([(475, 222), (588, 221)], fill=(111, 87, 64, 255), width=1.5)

        # ----- village / small town cluster in the middle -----
        self._house(a, 906, 75, 107, 222, (137, 132, 127), (58, 68, 81), 810,
                    [(255, 215, 142), (251, 201, 127), (132, 210, 223)])
        self._house(a, 974, 86, 76, 223, (158, 131, 111), (88, 61, 65), 812,
                    [(255, 218, 145), (255, 226, 166)])
        self._house(a, 1057, 60, 121, 222, (128, 134, 139), (68, 72, 86), 813,
                    [(134, 213, 225), (255, 219, 146)])
        self._house(a, 1114, 66, 94, 223, (153, 123, 108), (87, 62, 67), 814,
                    [(255, 218, 142), (252, 198, 124)])
        # water-tower silhouette behind the village roofs
        a.rect((1024, 83, 1028, 116), fill=(90, 98, 105, 255))
        a.rect((1048, 83, 1052, 116), fill=(90, 98, 105, 255))
        a.rrect((1015, 69, 1064, 88), radius=4, fill=(116, 120, 123, 255))
        a.polygon([(1010, 70), (1039.5, 55), (1069, 70)], fill=(75, 82, 93, 255))
        # second red farmhouse further along (enters after ~4.5 s)
        a.rect((1338, 166, 1426, 225), fill=(222, 197, 158, 255))
        a.polygon([(1329, 167), (1382, 128), (1436, 167)], fill=(121, 75, 70, 255))
        a.polygon([(1382, 128), (1436, 167), (1431, 173), (1382, 135)], fill=(155, 100, 84, 255))
        a.rect((1399, 130, 1411, 156), fill=(125, 84, 74, 255))
        a.polygon([(1400, 130), (1405, 121), (1411, 130)], fill=(95, 65, 66, 255))
        for wx, wy in ((1353, 180), (1398, 180), (1353, 204), (1398, 204)):
            a.rect((wx, wy, wx + 15, wy + 16), fill=(255, 213, 139, 255))
            a.line([(wx + 7.5, wy), (wx + 7.5, wy + 16)], fill=(120, 82, 69, 255), width=1.2)
        a.rect((1376, 204, 1393, 225), fill=(118, 73, 63, 255))
        # windmill silhouette at ~1670 (seated on the ridge)
        wm_x = 1668.0
        a.polygon([(wm_x - 16, 226), (wm_x - 7, 121), (wm_x + 7, 121), (wm_x + 17, 226)],
                  fill=(166, 143, 119, 255))
        a.polygon([(wm_x - 9, 122), (wm_x, 105), (wm_x + 9, 122)], fill=(90, 72, 75, 255))
        for ang in (0.5, 0.5 + math.pi / 2, 0.5 + math.pi, 0.5 + 3 * math.pi / 2):
            bx = wm_x + math.cos(ang) * 41
            by = 116 + math.sin(ang) * 41
            a.line([(wm_x, 116), (bx, by)], fill=(107, 86, 80, 255), width=2.4)
            a.line([(wm_x, 116), (lerp(wm_x, bx, 0.70), lerp(116, by, 0.70))],
                   fill=(196, 181, 155, 255), width=3.3)
            # slats
            for s in (0.42, 0.64, 0.85):
                cx, cy = lerp(wm_x, bx, s), lerp(116, by, s)
                px, py = -math.sin(ang) * 5, math.cos(ang) * 5
                a.line([(cx - px, cy - py), (cx + px, cy + py)], fill=(120, 97, 85, 255), width=1.0)
        a.circle(wm_x, 116, 4.0, fill=(74, 62, 67, 255))
        # small house near the end
        self._house(a, 1835, 92, 157, 226, (193, 157, 126), (93, 77, 83), 815,
                    [(255, 217, 142), (255, 207, 131)])
        a.rect((1870, 132, 1880, 160), fill=(105, 80, 78, 255))
        # little copse in the last third
        for tx, ts, seed in ((1505, 1.0, 4), (1548, 0.75, 5), (1722, 0.82, 6), (1784, 0.66, 7),
                             (1971, 0.9, 8), (2092, 0.72, 9), (2245, 0.9, 10)):
            self._tree(a, tx, 224 + 2 * math.sin(tx * 0.04), ts, seed + 300)

        # slender passing lamp posts + warm lamps (solid pole, glow painted last)
        self.near_lamps = [(206, 104), (558, 110), (764, 106), (1046, 102),
                           (1292, 108), (1486, 104), (1714, 107), (1946, 104), (2206, 108)]
        for lx, ly in self.near_lamps:
            a.line([(lx, 228), (lx, ly)], fill=(86, 91, 89, 255), width=3.4)
            a.line([(lx, ly + 4), (lx - 20, ly + 4)], fill=(86, 91, 89, 255), width=2.8)
            a.line([(lx - 20, ly + 4), (lx - 20, ly + 11)], fill=(86, 91, 89, 255), width=2.2)
            a.rrect((lx - 27, ly + 10, lx - 13, ly + 19), radius=3, fill=(104, 107, 100, 255))
            a.rrect((lx - 25, ly + 13, lx - 15, ly + 17), radius=1.5, fill=(255, 235, 172, 255))
        # draw glow onto the RGBA layer with Image.paste (alpha-blending via mask)
        for lx, ly in self.near_lamps:
            draw_glow(layer, lx - 20, ly + 15, 25, 24, (255, 224, 154), strength=122, power=2.0)
            draw_glow(layer, lx - 20, ly + 15, 11, 11, (255, 243, 201), strength=180, power=2.3)
        return layer.convert("RGB"), layer.getchannel("A")

    def _outside_view(self, t: float) -> Image.Image:
        work = self.sky.copy()
        sw_px, sh_px = int(round(self.SW * SS)), int(round(self.SH * SS))
        # far hills drift very slowly, near fields/poles flow quickly
        fx = int(round(8.0 * t * SS))
        fbox = (fx, 0, fx + sw_px, sh_px)
        work.paste(self.far_rgb.crop(fbox), (0, 0), self.far_mask.crop(fbox))
        nx = int(round((80.0 + 140.0 * t) * SS))
        nbox = (nx, 0, nx + sw_px, sh_px)
        work.paste(self.near_rgb.crop(nbox), (0, 0), self.near_mask.crop(nbox))
        # a 1-design-pixel rail-car bounce
        yoff = 1 if math.sin(t * 9.4 + 0.5) > 0.25 else 0
        outside = work.crop((0, int(round(yoff * SS)), sw_px, int(round((yoff + self.OH) * SS))))
        oa = Art(outside)
        # glass reflections of the carriage lights / window geometry
        oa.polygon([(28, 268), (154, 0), (181, 0), (55, 268)], fill=(245, 252, 247, 17))
        oa.polygon([(88, 268), (214, 0), (223, 0), (97, 268)], fill=(245, 252, 247, 10))
        oa.polygon([(628, 268), (754, 0), (762, 0), (636, 268)], fill=(245, 252, 247, 7))
        # soft warm band reflected from the ceiling light
        oa.polygon([(0, 0), (796, 0), (796, 15), (0, 28)], fill=(255, 238, 190, 20))
        return outside

    def render(self, t: float) -> Image.Image:
        img = self.base.copy()
        outside = self._outside_view(t)
        img.paste(outside, (int(round(82 * SS)), int(round(88 * SS))), self.win_mask)
        a = Art(img)
        # leaning hand straps swinging with a lazy, slightly out-of-phase motion
        for i, sx in enumerate((184, 362, 541, 720, 824)):
            ang = 0.060 * math.sin(t * 2.05 + i * 0.84) + 0.024 * math.sin(t * 0.8 + i * 1.7 + 0.5)
            sl = 41.0
            ex = sx - math.sin(ang) * sl + 1.2 * math.sin(t * 0.6 + i)
            ey = 54.0 + math.cos(ang) * sl
            a.line([(sx - 2.5, 56), (ex - 2.5, ey - 9)], fill=(47, 77, 91), width=3.0)
            a.line([(sx + 2.5, 56), (ex + 2.5, ey - 9)], fill=(56, 88, 99), width=3.0)
            a.line([(sx, 56), (ex, ey - 9)], fill=(116, 137, 140, 130), width=1.0)
            # triangular strap ends into the rounded hand loop
            a.line([(ex - 2.5, ey - 10), (ex - 10, ey - 3)], fill=(48, 78, 91), width=3.2)
            a.line([(ex + 2.5, ey - 10), (ex + 10, ey - 3)], fill=(48, 78, 91), width=3.2)
            a.ellipse((ex - 11.8, ey - 3, ex + 11.8, ey + 25), outline=(226, 213, 185), width=4.2)
            a.arc((ex - 11.8, ey - 3, ex + 11.8, ey + 25), 8, 128, fill=(131, 105, 90, 160), width=1.4)
            a.arc((ex - 11.8, ey - 3, ex + 11.8, ey + 25), 190, 282, fill=(255, 247, 222, 175), width=1.5)
            a.circle(sx, 54, 3.4, fill=(58, 81, 89))
        return finish_frame(img)


# ===========================================================================
# 5. MOUNTAIN SUNRISE — layered ridges, drifting mist, sun cresting the peaks
# ===========================================================================

def ridge_y(x: float, base: float, peaks: Sequence[tuple[float, float, float, float]],
            rough: Sequence[tuple[float, float, float]]) -> float:
    y = base
    for c, h, w, pw in peaks:
        d = abs(x - c) / w
        if d < 1.0:
            y -= h * ((1.0 - d) ** pw)
    for amp, period, phase in rough:
        y += amp * math.sin(x * math.tau / period + phase)
    return y


def draw_pine(a: Art, x: float, base: float, h: float, color: Sequence[int],
              snow: Sequence[int] | None = None) -> None:
    a.rect((x - 2.0, base - h * 0.16, x + 2.0, base + 3), fill=color)
    tiers = 4
    for k in range(tiers):
        u = k / (tiers - 1)
        yy = base - h * (0.13 + 0.70 * u)
        ww = h * (0.28 - 0.17 * u)
        top_y = base - h * (0.43 + 0.57 * u)
        a.polygon([(x, top_y), (x - ww, yy), (x - ww * 0.45, yy - 2), (x - ww * 0.62, yy + 4),
                   (x - ww * 0.18, yy - 2), (x, yy + 2), (x + ww * 0.18, yy - 2), (x + ww * 0.55, yy + 3),
                   (x + ww * 0.45, yy - 1), (x + ww, yy)], fill=color)
    if snow is not None:
        a.polygon([(x, base - h * 0.99), (x - h * 0.065, base - h * 0.85),
                   (x, base - h * 0.89), (x + h * 0.055, base - h * 0.86)],
                  fill=snow)


class MountainSunrise:
    SKY_PRE = [
        (0.00, (17, 27, 66)), (0.30, (44, 47, 103)), (0.56, (101, 75, 132)),
        (0.76, (187, 108, 134)), (0.90, (244, 148, 119)), (1.00, (254, 183, 123)),
    ]
    SKY_POST = [
        (0.00, (32, 59, 114)), (0.30, (75, 95, 154)), (0.56, (164, 115, 149)),
        (0.76, (245, 151, 127)), (0.90, (255, 185, 121)), (1.00, (255, 220, 151)),
    ]

    def __init__(self):
        self.stars = make_stars(68, 802, ylim=(0, 290), rmin=0.45, rmax=1.5)
        self.high_clouds = []
        for x, y, w, h, seed, speed, op, style in [
            (18, 50, 246, 66, 91, 4.5, 0.40, "cumulus"),
            (322, 100, 204, 44, 92, 3.0, 0.35, "wisp"),
            (572, 44, 232, 56, 93, 5.5, 0.34, "cumulus"),
            (776, 112, 172, 44, 94, 3.7, 0.32, "wisp"),
            (48, 188, 190, 42, 95, 2.6, 0.28, "wisp"),
        ]:
            self.high_clouds.append((x, y, seed, speed, op,
                                     make_cloud_mask(w, h, seed, n=6, blur=5.0, opacity=235, style=style)))
        self.far_spec = dict(base=383.0, peaks=[(105, 58, 155, 1.55), (304, 92, 190, 1.60),
                                                (536, 46, 155, 1.50), (668, 62, 155, 1.45),
                                                (835, 78, 170, 1.60), (1000, 50, 130, 1.50)],
                             rough=[(2.8, 113.0, 0.4), (1.6, 47.0, 1.2)])
        self.midfar_spec = dict(base=417.0, peaks=[(20, 70, 180, 1.50), (210, 100, 195, 1.70),
                                                  (440, 58, 180, 1.50), (650, 84, 200, 1.60),
                                                  (840, 106, 185, 1.70), (1020, 68, 170, 1.50)],
                                rough=[(2.4, 97.0, 0.3), (1.6, 59.0, 1.6)])
        self.mid_spec = dict(base=455.0, peaks=[(-30, 75, 220, 1.50), (150, 70, 170, 1.60),
                                               (420, 121, 225, 1.70), (680, 96, 190, 1.50),
                                               (890, 84, 210, 1.60), (1060, 78, 180, 1.50)],
                             rough=[(2.2, 83.0, 0.9), (1.7, 41.0, 0.5)])
        self.near_spec = dict(base=495.0, peaks=[(-20, 60, 210, 1.50), (220, 72, 200, 1.60),
                                                (500, 102, 250, 1.70), (760, 98, 215, 1.60),
                                                (990, 72, 190, 1.50)],
                              rough=[(2.0, 74.0, 1.7), (1.3, 37.0, 2.1)])
        self.fore_spec = dict(base=548.0, peaks=[(-20, 64, 170, 1.60), (70, 48, 140, 1.80),
                                                (940, 56, 190, 1.60), (1010, 60, 160, 1.60)],
                              rough=[(2.0, 89.0, 0.2), (1.3, 43.0, 1.3)])
        self.layer_specs = [self.far_spec, self.midfar_spec, self.mid_spec, self.near_spec, self.fore_spec]
        self.layer_xs = list(range(-12, W + 20, 6))
        self.layer_pts: list[list[tuple[float, float]]] = []
        for spec in self.layer_specs:
            self.layer_pts.append([(x, ridge_y(x, spec["base"], spec["peaks"], spec["rough"]))
                                   for x in self.layer_xs])
        # snow caps: a zig-zag lower edge under the real ridge contour so no
        # snow ever spills onto the sky
        self.snowcaps = []
        for c, h, w, pw in self.far_spec["peaks"]:
            if h < 55:
                continue
            x0, x1 = c - 0.30 * w, c + 0.30 * w
            top = []
            bot = []
            for i in range(15):
                xx = lerp(x0, x1, i / 14.0)
                yy = ridge_y(xx, self.far_spec["base"], self.far_spec["peaks"], self.far_spec["rough"])
                top.append((xx, yy))
                frac = abs(xx - c) / (0.30 * w)
                depth = h * 0.46 * (1.0 - 0.68 * frac)
                depth += (2.5 + 2.0 * math.sin(i * 2.7 + c)) * (1.0 - 0.4 * frac)
                bot.append((xx + 1.8 * math.sin(i * 3.1 + c), yy + depth))
            self.snowcaps.append((c, h, top + bot[::-1]))
        # valley mists: (x, y, mask, speed, stage, opacity, phase)
        self.mists = []
        for x, y, w, h, seed, speed, stage, op, style in [
            (24, 322, 470, 60, 101, 7.0, 0, 0.55, "cumulus"),
            (400, 350, 400, 48, 102, -5.0, 1, 0.50, "wisp"),
            (46, 386, 440, 54, 103, 8.0, 2, 0.52, "cumulus"),
            (430, 417, 440, 50, 104, -6.0, 2, 0.46, "wisp"),
            (105, 449, 420, 46, 105, 6.0, 3, 0.44, "cumulus"),
            (486, 470, 390, 42, 106, -4.0, 3, 0.36, "wisp"),
        ]:
            mask = make_cloud_mask(w, h, seed, n=7, blur=7.0, opacity=230, style=style)
            self.mists.append((x, y, mask, speed, stage, op, seed * 0.37))
        self.birds = [(86, 189, 20.0, 9.0, 7.5, 0.2), (122, 218, 23.0, 8.0, 6.4, 1.5),
                      (58, 235, 18.0, 10.0, 5.8, 3.1), (147, 175, 21.0, 8.5, 6.2, 4.4)]
        self.pines = []
        for x, h, seed in [(4, 55, 1), (31, 78, 2), (58, 65, 3), (84, 53, 4), (113, 42, 5),
                           (126, 32, 6), (902, 46, 7), (924, 66, 8), (948, 80, 9), (973, 54, 10)]:
            base = ridge_y(x, self.fore_spec["base"], self.fore_spec["peaks"], self.fore_spec["rough"]) + 3
            self.pines.append((x, base, h, seed))
        self.first_done = False

    def _draw_layer(self, a: Art, idx: int, p: float, highlight_alpha: int) -> None:
        spec = self.layer_specs[idx]
        cols_pre = [(101, 91, 139), (74, 78, 127), (51, 64, 110), (27, 46, 79), (12, 28, 42)]
        cols_post = [(127, 100, 151), (95, 77, 122), (64, 57, 97), (34, 44, 73), (19, 34, 41)]
        col = mixc(cols_pre[idx], cols_post[idx], p)
        pts = self.layer_pts[idx]
        a.polygon([(-20, H + 5)] + pts + [(W + 20, H + 5)], fill=col)
        if idx == 0:
            snow = mixc((173, 163, 206), (255, 223, 178), p)
            snow_shadow = mixc((141, 132, 183), (230, 169, 146), p)
            for c, h, poly in self.snowcaps:
                a.polygon(poly, fill=snow)
                # shaded half of the cap
                left_x = c - 0.24 * next(w for cc, hh, w, pw in self.far_spec["peaks"] if cc == c)
                right_x = c + 0.22 * next(w for cc, hh, w, pw in self.far_spec["peaks"] if cc == c)
                a.polygon([(c, ridge_y(c, self.far_spec["base"], self.far_spec["peaks"], self.far_spec["rough"]) + 2),
                           (right_x, ridge_y(right_x, self.far_spec["base"], self.far_spec["peaks"], self.far_spec["rough"]) + h * 0.34),
                           (c + 4, ridge_y(c, self.far_spec["base"], self.far_spec["peaks"], self.far_spec["rough"]) + h * 0.26)],
                          fill=rgba(snow_shadow, 120))
        # warm rim on the ridge line
        rim = mixc((196, 146, 181), (255, 205, 154), p)
        a.line(pts, fill=rgba(rim, highlight_alpha), width=1.6 if idx < 3 else 1.3)

    def _draw_mist_stage(self, img: Image.Image, stage: int, t: float, p: float) -> None:
        mcol = mixc((143, 126, 163), (255, 211, 172), p)
        for x, y, mask, speed, st, op, ph in self.mists:
            if st != stage:
                continue
            dx = x + speed * (t - 4.0) + 9.0 * math.sin(t * 0.26 + ph)
            dy = 2.0 * math.sin(t * 0.18 + ph * 1.3)
            paste_cloud(img, dx, y + dy, mask, mcol, op * (0.75 + 0.35 * p))

    def render(self, t: float) -> Image.Image:
        p = ease_range(t, 0.25, 7.4)
        img = new_frame(mix_stops(self.SKY_PRE, self.SKY_POST, p))
        a = Art(img)
        draw_stars(a, self.stars, t, strength=(1.0 - p) * 0.98, color=(228, 233, 255))
        # high clouds
        ccol = mixc((149, 127, 175), (255, 202, 173), p)
        for x, y, seed, speed, op, mask in self.high_clouds:
            dx = x + speed * (t - 4.0) + 5.0 * math.sin(t * 0.22 + seed)
            paste_cloud(img, dx, y, mask, ccol, op * (0.85 + 0.25 * p))
        # sun and its diffuse halo, well behind the ridgelines
        sun_e = ease_range(t, 0.55, 7.55)
        sx, sy = 622.0, lerp(384.0, 156.0, sun_e)
        draw_glow(img, sx, 366, 360, 180, mixc((238, 134, 135), (255, 190, 113), p),
                  strength=52 + 24 * p, power=1.6)
        draw_sun(img, sx, sy, 30.0, 166.0 + 60.0 * p,
                 core=(255, 226, 142), glow=mixc((255, 162, 117), (255, 203, 121), p),
                 strength=148 + 26 * p)
        a = Art(img)
        a.circle(sx, sy, 28.0, fill=(255, 220, 127))
        a.circle(sx - 7, sy - 7, 20.0, fill=(255, 244, 181, 145))
        # birds rising diagonally across the open sky
        for bx, by, vx, vy, size, ph in self.birds:
            x = bx + vx * t
            y = by - vy * t + 2.2 * math.sin(t * 0.9 + ph)
            flap = math.sin(t * 5.8 + ph)
            a.line([(x - size, y - 3.1 * flap), (x - size * 0.38, y - 1.0), (x, y),
                    (x + size * 0.38, y - 1.0), (x + size, y - 3.1 * flap)],
                   fill=(25, 31, 62, 185), width=1.6)
        # layered ridge / mist stack
        for idx in range(4):
            self._draw_layer(a, idx, p, 26 + int(52 * p) if idx == 0 else 20 + int(42 * p) if idx == 1 else 16 + int(30 * p))
            self._draw_mist_stage(img, idx, t, p)
            a = Art(img)
        # foreground ridge and pine silhouettes
        spec = self.fore_spec
        col = mixc((12, 28, 42), (19, 34, 41), p)
        a.polygon([(-20, H + 5)] + self.layer_pts[4] + [(W + 20, H + 5)], fill=col)
        for x, base, h, seed in self.pines:
            sway = 1.1 * math.sin(t * 0.8 + seed * 1.7) * (h / 70.0)
            pine_col = mixc((12, 28, 41), (20, 36, 42), p)
            snow_c = mixc((150, 144, 182), (255, 221, 181), p)
            draw_pine(a, x + sway, base, h, pine_col, snow_c if seed in (2, 9) else None)
        # tiny dark tufts along the foreground crest
        for gx, gy in ((24, 522), (76, 521), (106, 527), (882, 520), (910, 517)):
            for k in range(3):
                a.line([(gx + k * 4, gy), (gx + k * 4 - 2, gy - 5 + k)], fill=col, width=1.1)
        return finish_frame(img)


# ===========================================================================
# 6. OCEAN WAVES — turquoise sea rolling onto a sandy shore, gulls, sun glint
# ===========================================================================

class OceanWaves:
    def __init__(self):
        self.sun_x, self.sun_y = 692.0, 107.0
        self.clouds = []
        for x, y, w, h, seed, spd, op, style in [
            (30, 34, 240, 55, 121, 4.3, 0.40, "cumulus"),
            (278, 93, 170, 34, 122, 3.1, 0.34, "wisp"),
            (508, 36, 210, 44, 123, 5.1, 0.36, "wisp"),
            (775, 146, 176, 38, 124, 3.6, 0.34, "cumulus"),
        ]:
            self.clouds.append((x, y, seed, spd, op,
                                make_cloud_mask(w, h, seed, n=5, blur=4.5, opacity=228, style=style)))
        self.gulls = [
            (88, 91, 22.0, -3.5, 10.0, 0.2), (162, 132, 15.0, -2.0, 6.5, 1.7),
            (327, 79, 18.5, -2.7, 8.0, 2.5), (426, 157, 15.5, -3.2, 6.2, 4.0),
            (585, 98, 13.5, -1.8, 6.8, 5.1), (781, 67, 16.0, -2.4, 7.2, 0.9),
            (864, 184, 12.5, -3.0, 5.2, 3.3), (241, 176, 11.5, -1.5, 5.6, 2.1),
        ]
        rng = random.Random(8821)
        self.n_waves = 8
        self.wave_phase = [(k + 0.38) / self.n_waves + rng.uniform(-0.018, 0.018)
                           for k in range(self.n_waves)]
        self.wave_slant = [15.0 * math.sin(k * 1.31 + 0.5) + 3.0 * math.cos(k * 0.7)
                           for k in range(self.n_waves)]
        self.wave_curve_phase = [0.6 + k * 1.37 for k in range(self.n_waves)]
        self.foam_dots = []
        for k in range(self.n_waves):
            dots = []
            for _ in range(26):
                dots.append((rng.uniform(0.0, 1.0), rng.uniform(7.0, 17.0),
                             rng.uniform(1.0, 3.2), rng.uniform(0, math.tau)))
            self.foam_dots.append(dots)
        self.glints = []
        for _ in range(44):
            yy = rng.uniform(220, 444)
            spread = 14 + max(0.0, yy - 220) * 0.34
            gx = self.sun_x + rng.gauss(0, spread * 0.55)
            gx = clamp(gx, 580, 810)
            self.glints.append((gx, yy, rng.uniform(7, 30) * (0.65 + (yy - 220) / 350),
                                rng.uniform(0, math.tau), rng.uniform(0, 100)))
        self.sand_ripples = []
        for yy in (519, 526, 533):
            pts = [(x, yy + 3.0 * math.sin(x * 0.016 + yy)) for x in range(-10, 971, 14)]
            self.sand_ripples.append((pts, yy))
        self.island_x = 84.0

    def _shore_y(self, x: float, t: float) -> float:
        return (471.0 + 12.0 * math.sin(x * 0.010 + 0.5) + 0.018 * (x - 480.0)
                + 7.0 * math.sin(t * 1.15 - 0.35 + x * 0.002)
                + 2.2 * math.sin(x * 0.036 + 1.6))

    def _wave_y(self, k: int, x: float, base_y: float) -> float:
        return (base_y + self.wave_slant[k] * (x - 480.0) / 480.0
                + 9.5 * math.sin(x * 0.010 + self.wave_curve_phase[k])
                + 4.5 * math.sin(x * 0.023 + self.wave_curve_phase[k] * 2.3 + 0.8))

    def _draw_gull(self, a: Art, x: float, y: float, size: float, ph: float, t: float) -> None:
        flap = math.sin(t * 5.6 + ph)
        lift = size * (0.26 + 0.34 * flap)
        # far wing (soft grey shadow)
        a.line([(x - size * 1.2, y - lift * 0.60), (x - size * 0.60, y - lift * 1.22),
                (x - size * 0.22, y - lift * 0.26), (x, y)], fill=(105, 139, 148, 145),
               width=max(1.2, size * 0.15))
        a.line([(x + size * 1.2, y - lift * 0.60), (x + size * 0.60, y - lift * 1.22),
                (x + size * 0.22, y - lift * 0.26), (x, y)], fill=(105, 139, 148, 145),
               width=max(1.2, size * 0.15))
        # bright upper wings
        a.line([(x - size * 1.2, y - lift * 0.72), (x - size * 0.63, y - lift * 1.34),
                (x - size * 0.22, y - lift * 0.33), (x, y - 0.5)],
               fill=(254, 252, 242, 242), width=max(1.5, size * 0.18))
        a.line([(x + size * 1.2, y - lift * 0.72), (x + size * 0.63, y - lift * 1.34),
                (x + size * 0.22, y - lift * 0.33), (x, y - 0.5)],
               fill=(254, 252, 242, 242), width=max(1.5, size * 0.18))
        a.ellipse((x - size * 0.20, y - size * 0.11, x + size * 0.20, y + size * 0.15),
                  fill=(242, 238, 220, 240))
        a.line([(x + size * 0.42, y - lift * 0.93), (x + size * 1.2, y - lift * 0.72)],
               fill=(73, 87, 98, 145), width=max(0.8, size * 0.05))
        a.line([(x - size * 0.42, y - lift * 0.93), (x - size * 1.2, y - lift * 0.72)],
               fill=(73, 87, 98, 145), width=max(0.8, size * 0.05))

    def _draw_island(self, a: Art, t: float) -> None:
        # low, hazy island on the horizon with two tiny palms
        base_y = 213.0
        island = [(70, base_y), (86, 207), (112, 203), (142, 205), (174, 200), (209, 206),
                  (245, 209), (272, base_y)]
        a.polygon(island, fill=(84, 145, 152))
        a.polygon([(112, 203), (142, 205), (174, 200), (209, 206), (225, 211), (130, 211)],
                  fill=(74, 133, 144, 140))
        for px, ph, hh in ((143, 0.4, 36), (187, 1.4, 30)):
            lean = 3.0 * math.sin(t * 0.7 + ph)
            a.line([(px, 206), (px + lean * 0.4, 206 - hh * 0.55), (px + lean, 206 - hh)],
                   fill=(51, 104, 116), width=2.3)
            tx, ty = px + lean, 206 - hh
            for j in range(5):
                ang = -math.pi + j * (math.pi / 4) + 0.1 * math.sin(t * 1.1 + ph + j)
                ex = tx + math.cos(ang) * 23
                ey = ty + math.sin(ang) * 10 + 4.5 * (1 - abs(math.cos(ang)) * 0.4)
                a.line([(tx, ty), (tx + (ex - tx) * 0.55, ty + (ey - ty) * 0.5 - 4), (ex, ey)],
                       fill=(48, 101, 113), width=3.0)

    def render(self, t: float) -> Image.Image:
        img = new_frame([(0.0, (83, 186, 213)), (0.22, (140, 215, 223)),
                         (0.37, (231, 231, 205)), (0.41, (255, 219, 176)), (1.0, (255, 215, 170))])
        a = Art(img)
        draw_glow(img, self.sun_x, self.sun_y, 142, 142, (255, 231, 173), strength=144, power=2.0)
        a = Art(img)
        a.circle(self.sun_x, self.sun_y, 35.0, fill=(255, 235, 169))
        a.circle(self.sun_x - 8, self.sun_y - 8, 25.0, fill=(255, 248, 207, 160))
        # wispy clouds
        for x, y, seed, spd, op, mask in self.clouds:
            dx = x + spd * (t - 4.0) + 4.0 * math.sin(t * 0.25 + seed)
            paste_cloud(img, dx, y, mask, (255, 246, 229), op)
        # ---- sea base ----
        sea_h = 334.0
        sea = gradient_panel([(0.0, (116, 204, 199)), (0.25, (66, 174, 188)),
                              (0.57, (33, 147, 170)), (0.82, (20, 124, 154)), (1.0, (13, 108, 140))],
                             960.0, sea_h)
        a.paste(sea, 0, 209, polygon_mask([(0, 0), (960, 0), (960, sea_h), (0, sea_h)], 960.0, sea_h))
        a.line([(0, 213), (960, 213)], fill=(247, 250, 231, 60), width=1.6)
        draw_glow(img, self.sun_x, 224, 118, 33, (255, 238, 186), strength=74, power=1.8)
        a = Art(img)
        self._draw_island(a, t)
        # ---- gulls in the sky ----
        for bx, by, vx, vy, size, ph in self.gulls:
            x = bx + vx * t
            y = by + vy * t + 5.0 * math.sin(t * 0.65 + ph)
            self._draw_gull(a, x, y, size, ph, t)
        # ---- rolling wave bands, far to near ----
        waves = []
        for k in range(self.n_waves):
            prog = (self.wave_phase[k] + 0.115 * t) % 1.0
            base_y = 231.0 + prog * 286.0
            waves.append((base_y, k, prog))
        waves.sort()
        edge_xs = list(range(-18, W + 30, 12))
        for base_y, k, prog in waves:
            depth = clamp((base_y - 231.0) / 260.0)
            body = mixc((102, 199, 201), (18, 113, 147), depth)
            if k % 2:
                body = mixc(body, (13, 91, 129), 0.12)
            edge = [(x, self._wave_y(k, x, base_y)) for x in edge_xs]
            a.polygon(edge + [(W + 30, H + 20), (-18, H + 20)], fill=body)
            # darker lower belly immediately behind the crest
            belly = [(x, y + 16.0) for x, y in edge]
            a.polygon(edge + belly[::-1], fill=rgba(mixc(body, (8, 83, 120), 0.32), 72))
            # bright translucent lip under the foam
            lip = [(x, y + 8.5) for x, y in edge]
            a.polygon(edge + lip[::-1], fill=rgba(mixc(body, (209, 245, 235), 0.62), 92))
            # foam crest: stroke thickness and alpha grow toward the shore
            foam_a = int(155 + 86 * depth)
            a.line(edge, fill=(237, 252, 244, foam_a), width=lerp(2.2, 4.8, depth))
            # little broken foam flecks, bubbling just below the crest
            for u, yoff, rr, ph in self.foam_dots[k]:
                fx = u * (W + 24.0) - 12.0 + 5.0 * math.sin(t * 0.7 + ph)
                fy = self._wave_y(k, fx, base_y) + yoff + 2.2 * math.sin(t * 1.5 + ph)
                al = int((0.55 + 0.45 * math.sin(t * 1.9 + ph * 1.3)) * (145 + 70 * depth))
                if al > 8:
                    a.circle(fx, fy, rr * (0.7 + 0.5 * depth), fill=(239, 252, 245, al))
            # occasional bright scallop loops along the crest
            if depth > 0.25:
                for j in range(7):
                    sx = 74 + j * 132 + 34 * math.sin(k * 2.1 + j * 1.4)
                    sy = self._wave_y(k, sx, base_y)
                    a.arc((sx - 18, sy - 5, sx + 18, sy + 8), 8, 164,
                          fill=(241, 253, 245, int(115 + 45 * depth)), width=1.5)
        # ---- sun glints on the water ----
        for gx, gy, glen, ph, gspeed in self.glints:
            if gy > 444:
                continue
            xx = gx + 8.0 * math.sin(t * 1.05 + ph) + 4.5 * math.sin(t * 0.55 + ph * 1.7)
            yy = gy + 2.0 * math.sin(t * 1.7 + ph)
            pulse = 0.50 + 0.50 * math.sin(t * 2.0 + ph)
            al = int(50 + 110 * pulse)
            length = glen * (0.75 + 0.35 * pulse)
            a.line([(xx - length / 2, yy), (xx + length / 2, yy)],
                   fill=(255, 238, 190, al), width=2.2)
            if glen > 22 and pulse > 0.62:
                a.line([(xx - length * 0.28, yy - 3), (xx + length * 0.28, yy - 3)],
                       fill=(255, 245, 210, int(al * 0.65)), width=1.2)
        # ---- sandy shore, wet edge, foam swash ----
        shore = [(x, self._shore_y(x, t)) for x in range(-12, W + 16, 10)]
        a.polygon(shore + [(W + 16, H + 12), (-12, H + 12)], fill=(234, 201, 150))
        # gentle dry-sand shading bands toward the bottom
        a.polygon([(x, y + 25) for x, y in shore] + [(W + 16, H + 12), (-12, H + 12)],
                  fill=(225, 187, 132, 120))
        a.polygon([(x, y + 64) for x, y in shore] + [(W + 16, H + 12), (-12, H + 12)],
                  fill=(207, 168, 114, 125))
        wet = [(x, y) for x, y in shore] + [(x, y + 20.0 + 2.0 * math.sin(x * 0.04 + t * 0.6)) for x, y in shore[::-1]]
        a.polygon(wet, fill=(172, 142, 108, 114))
        a.line([(x, y + 10.0 + 1.5 * math.sin(x * 0.04 + t * 0.6)) for x, y in shore],
               fill=(248, 252, 240, 96), width=2.4)
        # foam edge strokes + scattered bubbles on the swash line
        a.line(shore, fill=(247, 252, 243, 224), width=4.4)
        a.line([(x, y + 7.5 + 1.5 * math.sin(t * 0.8 + x * 0.014)) for x, y in shore],
               fill=(228, 248, 241, 134), width=2.1)
        for i in range(0, len(shore), 2):
            x, y = shore[i]
            ph = i * 1.73
            r = 1.3 + 1.4 * (0.5 + 0.5 * math.sin(t * 1.3 + ph))
            a.circle(x + 5 * math.sin(ph), y + 10 + 3 * math.sin(t + ph), r,
                     fill=(246, 252, 244, 160))
            if i % 6 == 0:
                a.circle(x + 12, y + 3.5, 1.4, fill=(249, 253, 246, 195))
        # sand ripples
        for pts, yy in self.sand_ripples:
            a.line(pts, fill=(172, 132, 92, 55), width=1.4)
            a.line([(x, y + 1.8) for x, y in pts], fill=(255, 232, 186, 50), width=1.0)
        # small starfish with freckles
        sx, sy, sr = 167.0, 511.0, 19.0
        ang0 = -math.pi / 2 + 0.18
        star = []
        for i in range(10):
            ang = ang0 + i * math.pi / 5
            rr = sr if i % 2 == 0 else sr * 0.43
            star.append((sx + rr * math.cos(ang), sy + rr * 0.78 * math.sin(ang)))
        a.polygon([(x + 2, y + 3) for x, y in star], fill=(114, 87, 72, 70))
        a.polygon(star, fill=(236, 129, 91))
        a.circle(sx, sy, sr * 0.24, fill=(250, 172, 117))
        for i in range(0, 10, 2):
            ang = ang0 + i * math.pi / 5
            a.circle(sx + sr * 0.62 * math.cos(ang), sy + sr * 0.62 * 0.78 * math.sin(ang), 1.4,
                     fill=(255, 202, 149, 210))
        # two little scallop shells
        for cx, cy, rw, rh, col, rot in ((775, 516, 18, 12, (247, 223, 190), 0.1),
                                         (822, 502, 12, 8, (244, 205, 180), -0.25)):
            a.ellipse((cx - rw, cy - 3, cx + rw, cy + 6), fill=(152, 116, 88, 70))
            pts = []
            for i in range(13):
                th = math.pi + i * math.pi / 12
                px = cx + math.cos(th) * rw
                py = cy + math.sin(th) * rh + 3
                pts.append((px, py + math.sin(th + rot) * 4))
            a.polygon(pts + [(cx + rw * 0.25, cy + 4), (cx - rw * 0.25, cy + 4)], fill=col)
            for i in range(1, 6):
                th = math.pi + i * math.pi / 6
                a.line([(cx, cy + 1), (cx + math.cos(th) * rw * 0.93, cy + math.sin(th) * rh * 0.93 + 3)],
                       fill=(184, 143, 116, 150), width=1.1)
            a.circle(pts[6][0], pts[6][1] + 5, rw * 0.19, fill=(248, 234, 213))
        # a few sand grains / pebbles near the foreground
        for px, py, rr in ((303, 531, 2.3), (325, 522, 1.4), (617, 532, 2.0), (891, 526, 1.6), (64, 523, 1.8)):
            a.ellipse((px - rr * 1.6, py - rr, px + rr * 1.6, py + rr), fill=(159, 123, 92, 105))
        return finish_frame(img)


# ===========================================================================
# 7. NIGHT CITY — moon, stars, lit windows, blinking lights, traffic + signal
# ===========================================================================

class NightCity:
    def __init__(self):
        self.moon = (774.0, 116.0)
        self.stars = [s for s in make_stars(150, 1707, ylim=(0, 238), rmin=0.42, rmax=1.6)
                      if math.hypot(s[0] - self.moon[0], s[1] - self.moon[1]) > 67.0]
        self.twig_stars = make_stars(10, 994, ylim=(20, 200), rmin=1.2, rmax=2.0)
        self.twig_stars = [s for s in self.twig_stars
                           if math.hypot(s[0] - self.moon[0], s[1] - self.moon[1]) > 67.0]
        self.cloud_specs = [
            (25, 54, 260, 49, 81, 3.8, 0.38, "wisp"),
            (492, 84, 220, 40, 82, 2.5, 0.30, "wisp"),
            (592, 128, 190, 40, 83, 4.7, 0.35, "cumulus"),
            (280, 122, 150, 31, 84, 3.2, 0.25, "wisp"),
        ]
        self.clouds = [(x, y, seed, spd, op, make_cloud_mask(w, h, seed, n=5, blur=4.5,
                                                             opacity=230, style=style))
                       for x, y, w, h, seed, spd, op, style in self.cloud_specs]
        # far skyline (base 389) and mid skyline (base 445)
        self.far_blocks = [
            (-25, 55, 353, 390, 701), (28, 42, 340, 390, 702), (72, 50, 361, 390, 703),
            (120, 36, 333, 390, 704), (164, 58, 355, 390, 705), (226, 46, 330, 390, 706),
            (276, 44, 363, 390, 707), (330, 52, 342, 390, 708), (388, 38, 325, 390, 709),
            (432, 60, 352, 390, 710), (498, 40, 339, 390, 711), (545, 53, 365, 390, 712),
            (603, 44, 332, 390, 713), (650, 58, 353, 390, 714), (713, 46, 343, 390, 715),
            (765, 44, 364, 390, 716), (814, 56, 334, 390, 717), (875, 48, 351, 390, 718),
            (926, 58, 328, 390, 719),
        ]
        self.mid_blocks = [
            (-30, 91, 307, 445, 730), (50, 62, 253, 445, 731), (108, 78, 323, 445, 732),
            (176, 58, 291, 445, 733), (236, 84, 344, 445, 734), (313, 66, 247, 445, 735),
            (372, 73, 316, 445, 736), (439, 56, 283, 445, 737), (489, 80, 332, 445, 738),
            (566, 58, 276, 445, 739), (622, 86, 325, 445, 740), (704, 67, 301, 445, 741),
            (767, 78, 347, 445, 742), (841, 70, 275, 445, 743), (906, 66, 312, 445, 744),
        ]
        self.far_windows: list[dict] = []
        for x, w, top, base, seed in self.far_blocks:
            self.far_windows += make_windows(x, top, w, base - top, base, 8, 9, 2.3, 3.3,
                                             seed, margin_x=4, margin_top=5, margin_bottom=4)
        for i, wd in enumerate(self.far_windows):
            if i % 6 == 0:
                wd["color"] = (132, 215, 244)
        self.mid_windows: list[dict] = []
        for x, w, top, base, seed in self.mid_blocks:
            self.mid_windows += make_windows(x, top, w, base - top, base, 10.6, 13.6, 4.8, 6.8,
                                             seed, margin_x=8, margin_top=11, margin_bottom=9)
        for i, wd in enumerate(self.mid_windows):
            if i % 9 == 0:
                wd["color"] = (132, 217, 243)
            elif i % 17 == 0:
                wd["color"] = (247, 144, 186)
        rng = random.Random(556)
        candidates = [wd for wd in self.mid_windows if 0.47 <= wd["rank"] < 0.78]
        rng.shuffle(candidates)
        self.dyn_windows = []
        for wd in candidates[:20]:
            self.dyn_windows.append(dict(wd, phase=rng.uniform(0, math.tau), speed=rng.uniform(0.9, 2.1)))
        # traffic streams: (dir, y, base_colours, count, speed, length, phase)
        self.traffic = []
        for lane, (direction, yy, cols, count, speed, lmin, lmax) in enumerate([
            (-1, 486.0, [(255, 92, 82), (255, 70, 75), (255, 130, 98)], 5, 64.0, 42.0, 88.0),
            (+1, 521.0, [(255, 229, 165), (255, 218, 151), (255, 240, 192)], 4, 88.0, 68.0, 116.0),
        ]):
            for j in range(count):
                self.traffic.append({
                    "dir": direction, "y": yy + 2.5 * math.sin(j * 1.7),
                    "col": cols[j % len(cols)],
                    "speed": speed * (0.82 + 0.16 * j / max(1, count - 1)) * (1.0 if direction > 0 else -1.0),
                    "length": lerp(lmin, lmax, (j * 0.37 + 0.2) % 1.0),
                    "phase": (j + 0.15) * 250.0 + (60 if lane else 0),
                    "thick": 2.6 if direction < 0 else 3.0,
                })
        self.base = self._build_base()

    def _build_base(self) -> Image.Image:
        img = new_frame([(0.0, (5, 10, 32)), (0.32, (12, 20, 53)), (0.58, (29, 33, 77)),
                         (0.80, (58, 44, 96)), (1.0, (57, 41, 84))])
        # gentle star-cloud haze behind the skyline
        draw_glow(img, 410, 114, 430, 96, (85, 90, 158), strength=26, power=1.6)
        draw_glow(img, self.moon[0], self.moon[1], 186, 176, (152, 161, 222), strength=82, power=2.1)
        draw_glow(img, self.moon[0], self.moon[1], 86, 86, (255, 236, 180), strength=106, power=2.3)
        a = Art(img)
        mx, my = self.moon
        a.circle(mx, my, 48.0, fill=(246, 236, 188))
        a.circle(mx - 8, my - 8, 41.0, fill=(255, 247, 211, 105))
        for ex, ey, erx, ery, ec in ((mx - 17, my - 9, 15, 9, 190), (mx + 16, my + 8, 11, 9, 185),
                                     (mx - 3, my + 19, 9, 6, 190), (mx + 21, my - 11, 7, 5, 190),
                                     (mx - 22, my + 12, 6, 5, 190)):
            a.ellipse((ex - erx, ey - ery, ex + erx, ey + ery), fill=rgba((185, 170, 137), ec))
        a.arc((mx - 47, my - 47, mx + 47, my + 47), 202, 250, fill=(255, 255, 233, 175), width=2.2)
        # far skyline
        a = Art(img)
        for x, w, top, base, seed in self.far_blocks:
            a.rect((x, top, x + w, base + 2), fill=(26, 36, 77))
        draw_window_grid(a, self.far_windows, 0.48, dim=0.82)
        draw_glow(img, 480, 392, 500, 38, (65, 66, 127), strength=32, power=1.8)
        a = Art(img)
        # mid skyline
        rng = random.Random(347)
        for i, (x, w, top, base, seed) in enumerate(self.mid_blocks):
            col = mixc((17, 26, 59), (25, 31, 70), rng.random() * 0.8)
            a.rect((x, top, x + w, base + 2), fill=col)
            a.line([(x, top + 1.5), (x + w, top + 1.5)], fill=(111, 120, 176, 78), width=1.2)
            # shadowed side wall
            a.rect((x + w - 5, top + 3, x + w, base), fill=rgba(mixc(col, (8, 12, 33), 0.42), 165))
            # occasional rooftop step or slab
            if i % 3 == 0:
                a.rect((x + 7, top - 6, x + w * 0.60, top + 2), fill=mixc(col, (35, 41, 82), 0.34))
            if i % 4 == 1:
                a.rect((x + w * 0.55, top - 4, x + w * 0.72, top + 2), fill=mixc(col, (43, 44, 87), 0.3))
        # rooftop details: masts, water tank, crown, billboard
        mast_c = (10, 15, 36)
        a.line([(345, 242), (345, 204)], fill=mast_c, width=2.3)
        a.line([(335, 220), (355, 220)], fill=mast_c, width=1.6)
        a.line([(338, 212), (352, 212)], fill=mast_c, width=1.3)
        a.rect((322, 236, 368, 248), fill=(26, 33, 70))
        a.rect((327, 238, 363, 247), fill=(22, 29, 62))
        a.line([(875, 274), (875, 236)], fill=mast_c, width=2.0)
        a.line([(867, 248), (883, 248)], fill=mast_c, width=1.4)
        a.line([(869, 256), (881, 256)], fill=mast_c, width=1.2)
        # water tank on a low roof
        a.rect((180, 279, 211, 296), fill=(16, 24, 54))
        a.polygon([(176, 279), (195, 268), (215, 279)], fill=(17, 25, 55))
        a.line([(184, 296), (184, 303)], fill=mast_c, width=1.8)
        a.line([(207, 296), (207, 303)], fill=mast_c, width=1.8)
        # neon roof sign on tower 345
        a.rrect((321, 251, 370, 279), radius=4, fill=(16, 19, 45), outline=(239, 130, 183, 165), width=2.0)
        a.line([(329, 263), (341, 263), (341, 272), (329, 272)], fill=(125, 229, 237, 225), width=2.0)
        a.arc((339, 259, 351, 270), -80, 86, fill=(125, 229, 237, 225), width=2.0)
        a.line([(352, 260), (362, 260)], fill=(250, 159, 204, 230), width=2.0)
        a.line([(352, 266), (359, 266)], fill=(250, 159, 204, 230), width=2.0)
        draw_window_grid(a, self.mid_windows, 0.47, dim=0.95)
        # warm/cyan billboard smear glows
        draw_glow(img, 345, 265, 53, 34, (244, 125, 181), strength=28, power=1.9)
        draw_glow(img, 512, 397, 150, 60, (73, 70, 130), strength=25, power=1.8)
        a = Art(img)
        # side walk and curb
        a.rect((-10, 443, 970, 468), fill=(21, 28, 54))
        a.line([(-10, 444), (970, 444)], fill=(108, 114, 157, 115), width=1.8)
        a.line([(-10, 465), (970, 465)], fill=(9, 13, 32), width=3.6)
        for xx in range(10, 970, 68):
            a.line([(xx, 446), (xx - 5, 463)], fill=(113, 119, 158, 28), width=1.0)
        # road gradient
        road_h = 82.0
        road = gradient_panel([(0.0, (16, 22, 46)), (0.38, (12, 17, 37)), (1.0, (6, 10, 25))],
                              960.0, road_h)
        a.paste(road, 0, 464, polygon_mask([(0, 0), (960, 0), (960, road_h), (0, road_h)], 960.0, road_h))
        a.line([(-10, 469), (970, 469)], fill=(92, 98, 138, 75), width=1.4)
        a.line([(-10, 537), (970, 537)], fill=(80, 85, 121, 85), width=1.6)
        for x0 in range(24, 950, 72):
            a.rect((x0, 501, x0 + 36, 504), fill=(133, 137, 173, 105))
        # subtle wet sheen on the road
        draw_glow(img, 480, 494, 460, 26, (49, 51, 96), strength=26, power=1.8)
        a = Art(img)
        # street lamps receding along the sidewalk
        for lx, lt, arm in ((390, 320, 1), (680, 326, -1)):
            a.line([(lx, 459), (lx, lt + 20), (lx + arm * 8, lt + 6), (lx + arm * 22, lt + 6)],
                   fill=(20, 29, 55), width=4.0)
            a.rrect((lx + arm * 22 - 10, lt + 2, lx + arm * 22 + 10, lt + 11), radius=4, fill=(28, 35, 63))
            draw_glow(img, lx + arm * 22, lt + 14, 44, 40, (255, 210, 139), strength=74, power=2.0)
            draw_glow(img, lx + arm * 22, lt + 14, 12, 11, (255, 241, 202), strength=210, power=2.4)
            a = Art(img)
            a.circle(lx + arm * 22, lt + 13, 4.2, fill=(255, 242, 200))
        # foreground traffic signal pole, arm and housing
        pc = (17, 25, 50)
        a.line([(72, 527), (72, 357), (86, 341), (236, 341)], fill=pc, width=7.0)
        a.line([(74, 520), (74, 358), (88, 343), (234, 343)], fill=(69, 82, 121, 90), width=1.2)
        a.rect((57, 521, 87, 531), fill=(16, 23, 46))
        a.line([(250, 341), (250, 350)], fill=pc, width=5.0)
        a.rrect((220, 348, 276, 458), radius=13, fill=(13, 18, 37),
                outline=(88, 91, 120, 205), width=2.2)
        a.rrect((226, 354, 270, 452), radius=9, fill=(9, 13, 28))
        for cy in (378, 403, 430):
            a.circle(248, cy, 13.2, fill=(28, 33, 48))
            a.arc((232, cy - 20, 264, cy + 4), 196, 345, fill=(70, 74, 96, 190), width=3.2)
        # small yellow/black hazard band on pole
        for z in range(3):
            a.rect((67.5, 488 + z * 9, 76.5, 492 + z * 9), fill=(202, 159, 71, 180))
        return img

    def _signal_state(self, t: float) -> str:
        if t < 2.55:
            return "red"
        if t < 6.15:
            return "green"
        if t < 7.15:
            return "amber"
        return "red"

    def _draw_traffic(self, img: Image.Image, a: Art, t: float) -> None:
        span = W + 250.0
        for car in self.traffic:
            d = car["dir"]
            u = (car["phase"] + abs(car["speed"]) * t) % span
            x = (-125.0 + u) if d > 0 else (W + 125.0 - u)
            y = car["y"] + 1.0 * math.sin(t * 2.0 + car["phase"] * 0.01)
            col = car["col"]
            length = car["length"]
            # road glow under the trail
            draw_glow(img, x - d * length * 0.4, y + 5, length * 0.62, 6.0, col, strength=22, power=1.7)
            a = Art(img)
            # tapered light trail behind the moving head
            steps = 9
            for s in range(steps):
                u0 = s / steps
                seg_a = x - d * length * u0
                seg_b = x - d * length * (u0 + 1.02 / steps)
                al = int((1.0 - u0) ** 1.6 * 155)
                a.line([(seg_b, y), (seg_a, y)], fill=rgba(col, al), width=car["thick"] * (0.55 + 0.55 * (1 - u0)))
            # bloom at the head
            draw_glow(img, x, y, 16 if d > 0 else 12, 7.5, col, strength=150 if d > 0 else 122, power=2.1)
            a = Art(img)
            a.ellipse((x - 5.4, y - 2.8, x + 5.4, y + 2.8), fill=mixc(col, (255, 247, 224), 0.52))
            a.ellipse((x - 9.5, y - 1.2, x + 9.5, y + 1.2), fill=rgba(mixc(col, (255, 255, 255), 0.34), 150))
        # thin secondary reflections of red / gold on the road surface
        draw_glow(img, 480, 510, 400, 19, (71, 54, 92), strength=22, power=1.8)

    def render(self, t: float) -> Image.Image:
        img = self.base.copy()
        a = Art(img)
        # twinkling stars (drawn over the base sky, but never over the moon)
        draw_stars(a, self.stars, t, strength=0.95, color=(223, 230, 255))
        draw_stars(a, self.twig_stars, t, strength=1.0, color=(255, 238, 208))
        # wispy high clouds drift across the moonlit sky
        for x, y, seed, spd, op, mask in self.clouds:
            dx = x + spd * (t - 4.0) + 5.0 * math.sin(t * 0.22 + seed)
            paste_cloud(img, dx, y, mask, (61, 69, 119), op)
        a = Art(img)
        # dynamic windows switching on and off, staggered through the clip
        for wd in self.dyn_windows:
            lit = 0.5 + 0.5 * math.sin(t * wd["speed"] + wd["phase"])
            if lit > 0.42:
                al = int(clamp((lit - 0.30) / 0.48) * 250)
                a.rect(wd["box"], fill=rgba(wd["color"], al))
        # shooting star, brief and soft, around 4.5-5.1 s
        u = remap(t, 4.35, 5.15)
        if 0.01 < u < 0.99:
            head_x = lerp(440.0, 610.0, u)
            head_y = lerp(44.0, 101.0, u)
            tail = 62.0 * math.sin(math.pi * u) ** 0.45
            alpha = int(math.sin(math.pi * u) * 190)
            a.line([(head_x - tail, head_y - tail * 0.35), (head_x, head_y)],
                   fill=(245, 243, 255, alpha), width=2.0)
            a.line([(head_x - tail * 0.68, head_y - tail * 0.23), (head_x, head_y)],
                   fill=(255, 255, 255, int(alpha * 0.62)), width=1.0)
            a.circle(head_x, head_y, 2.2, fill=(255, 252, 236, alpha))
        # pulsing roof sign glow
        pulse = 0.82 + 0.18 * math.sin(t * 1.8 + 0.4)
        draw_glow(img, 345, 265, 60, 38, (244, 125, 181), strength=int(36 * pulse), power=1.9)
        a = Art(img)
        # traffic streams
        self._draw_traffic(img, a, t)
        a = Art(img)
        # traffic signal lenses
        state = self._signal_state(t)
        lens_cols = {"red": ((255, 86, 85), 378), "amber": ((255, 190, 86), 403),
                     "green": ((96, 238, 180), 430)}
        for sname, (lc, cy) in lens_cols.items():
            active = (state == sname)
            if active:
                draw_glow(img, 248, cy, 42, 42, lc, strength=164, power=2.2)
                a = Art(img)
                a.circle(248, cy, 11.6, fill=lc)
                a.circle(248 - 3.2, cy - 3.2, 5.2, fill=mixc(lc, (255, 255, 255), 0.52))
                a.ellipse((240, cy + 5, 257, cy + 10), fill=rgba(mixc(lc, (255, 255, 255), 0.35), 85))
        # aircraft-warning beacons on towers
        for bx, by, ph in ((345, 202, 0.0), (875, 234, 1.7)):
            bl = 0.5 + 0.5 * math.sin(t * 3.4 + ph)
            if bl > 0.32:
                draw_glow(img, bx, by, 12, 12, (255, 88, 91), strength=int(132 * bl), power=2.0)
                a = Art(img)
                a.circle(bx, by, 2.7, fill=(255, 147, 139, int(160 + 90 * bl)))
        # a soft sky glow at the far horizon
        draw_glow(img, 490, 441, 430, 30, (132, 92, 145), strength=18, power=1.8)
        return finish_frame(img)


# ===========================================================================
# 8. FOREST SUNLIGHT — layered green trees, slanting sunbeams, pollen, leaves
# ===========================================================================

def draw_trunk_shape(a: Art, x: float, top: float, base: float, wb: float, wt: float,
                     lean: float, color: Sequence[int], seed: int,
                     highlight: Sequence[int] | None = None, alpha: int = 255) -> None:
    rng = random.Random(seed)
    ys = [lerp(top, base, i / 12.0) for i in range(13)]
    centers = []
    widths = []
    for i, yy in enumerate(ys):
        u = i / 12.0
        cx = x + lean * u + 3.6 * math.sin(math.pi * u + seed * 0.31)
        ww = lerp(wt, wb, u) * (1.0 + 0.055 * math.sin(i * 1.51 + seed))
        centers.append(cx)
        widths.append(ww)
    left = [(c - w / 2.0, yy) for c, w, yy in zip(centers, widths, ys)]
    right = [(c + w / 2.0, yy) for c, w, yy in zip(centers, widths, ys)]
    a.polygon(left + right[::-1], fill=rgba(color, alpha))
    if highlight is not None:
        hl_l = [(c + w * 0.10, yy) for c, w, yy in zip(centers, widths, ys)]
        hl_r = [(c + w * 0.36, yy) for c, w, yy in zip(centers, widths, ys)]
        a.polygon(hl_l + hl_r[::-1], fill=rgba(highlight, min(255, int(alpha * 0.78))))
        edge = [(c + w * 0.48, yy) for c, w, yy in zip(centers, widths, ys)]
        a.line(edge, fill=rgba(mixc(highlight, (199, 200, 131), 0.43), 150), width=1.6)
    # bark lines
    dark = mixc(color, (7, 28, 30), 0.40)
    nlines = 3 if wb > 24 else 2
    for j in range(nlines):
        y0 = rng.uniform(top + 25, base - 55)
        xoff = rng.uniform(-0.34, 0.18)
        pts = []
        for k in range(4):
            yy = min(base - 8, y0 + k * rng.uniform(18, 30))
            u = (yy - top) / max(1.0, base - top)
            c = x + lean * u + 3.6 * math.sin(math.pi * u + seed * 0.31)
            pts.append((c + widths[min(12, int(u * 12))] * (xoff + rng.uniform(-0.05, 0.04)), yy))
        a.line(pts, fill=rgba(dark, int(alpha * 0.66)), width=rng.uniform(1.1, 2.0))
    if wb > 26:
        # a couple of knots
        for _ in range(2):
            ky = rng.uniform(top + 80, base - 50)
            u = (ky - top) / max(1.0, base - top)
            kx = x + lean * u + widths[min(12, int(u * 12))] * rng.uniform(-0.18, 0.16)
            a.ellipse((kx - 4.2, ky - 6, kx + 4.2, ky + 6), outline=rgba(dark, 140), width=1.3)
            a.ellipse((kx - 1.6, ky - 2.5, kx + 1.6, ky + 2.5), fill=rgba(dark, 120))


def draw_foliage_cluster(a: Art, cx: float, cy: float, rx: float, ry: float, seed: int,
                         colors: Sequence[Sequence[int]], count: int = 36,
                         leaf_size: tuple[float, float] = (10.0, 19.0), alpha: int = 242,
                         backdrop: bool = True) -> None:
    rng = random.Random(seed)
    if backdrop:
        a.ellipse((cx - rx * 0.82, cy - ry * 0.76, cx + rx * 0.82, cy + ry * 0.76),
                  fill=rgba(colors[0], int(alpha * 0.76)))
    for i in range(count):
        ang = rng.uniform(0, math.tau)
        rad = math.sqrt(rng.random()) * 0.95
        px = cx + math.cos(ang) * rx * rad
        py = cy + math.sin(ang) * ry * rad
        ln = rng.uniform(*leaf_size)
        wd = ln * rng.uniform(0.34, 0.51)
        lang = rng.uniform(-math.pi, math.pi)
        # lean the palette lighter toward the upper-right of each cluster
        bias = (px - cx) / max(1.0, rx) * 0.22 + (cy - py) / max(1.0, ry) * 0.22
        cidx = int(clamp((bias + 0.5) * (len(colors) - 1) + rng.uniform(-1.2, 1.2), 0, len(colors) - 1))
        col = colors[cidx]
        a.polygon(leaf_polygon(px, py, ln, wd, lang), fill=rgba(col, alpha))
        if i % 3 == 0:
            ca, sa = math.cos(lang), math.sin(lang)
            a.line([(px - ca * ln * 0.36, py - sa * ln * 0.36),
                    (px + ca * ln * 0.40, py + sa * ln * 0.40)],
                   fill=rgba(mixc(col, (193, 209, 131), 0.40), 135), width=0.9)


def draw_fern(a: Art, bx: float, by: float, h: float, lean: float, seed: int,
              color: Sequence[int], light: Sequence[int]) -> None:
    rng = random.Random(seed)
    p0 = (bx, by)
    p1 = (bx + lean * 0.22, by - h * 0.56)
    p2 = (bx + lean, by - h)

    def q(u: float) -> tuple[float, float]:
        v = 1.0 - u
        return (v * v * p0[0] + 2 * v * u * p1[0] + u * u * p2[0],
                v * v * p0[1] + 2 * v * u * p1[1] + u * u * p2[1])

    def dq(u: float) -> tuple[float, float]:
        return (2 * (1 - u) * (p1[0] - p0[0]) + 2 * u * (p2[0] - p1[0]),
                2 * (1 - u) * (p1[1] - p0[1]) + 2 * u * (p2[1] - p1[1]))

    stem = [q(u) for u in [i / 14.0 for i in range(15)]]
    a.line(stem, fill=mixc(color, (18, 50, 40), 0.30), width=max(1.8, h * 0.020))
    a.line([(x + 1.2, y - 0.2) for x, y in stem], fill=rgba(light, 100), width=1.0)
    for k, u in enumerate((0.16, 0.27, 0.38, 0.49, 0.60, 0.71, 0.81, 0.91)):
        px, py = q(u)
        tx, ty = dq(u)
        tang = math.atan2(ty, tx)
        env = math.sin(math.pi * min(0.98, u + 0.06)) ** 0.55 * (1.0 - 0.25 * u)
        ln = h * 0.275 * env
        for side in (-1, 1):
            ang = tang + side * (1.06 - 0.08 * u) + 0.055 * math.sin(seed + k * 1.7 + side)
            L = ln * rng.uniform(0.88, 1.03)
            wd = L * 0.34
            cx = px + math.cos(ang) * L * 0.50
            cy = py + math.sin(ang) * L * 0.50
            col = light if (k + (1 if side > 0 else 0)) % 2 == 0 else color
            a.polygon(leaf_polygon(cx, cy, L, wd, ang), fill=col)
            a.line([(px, py), (px + math.cos(ang) * L * 0.91, py + math.sin(ang) * L * 0.91)],
                   fill=rgba(mixc(col, (193, 207, 132), 0.38), 155), width=0.95)
            # two tiny leaflets along the pinna
            for f in (0.38, 0.64):
                nx, ny = px + math.cos(ang) * L * f, py + math.sin(ang) * L * f
                for sign in (-1, 1):
                    la = ang + sign * 0.95
                    a.line([(nx, ny), (nx + math.cos(la) * L * 0.22, ny + math.sin(la) * L * 0.22)],
                           fill=rgba(col, 230), width=1.8)
    # a small curled fiddlehead at the tip
    tx, ty = p2
    a.arc((tx - 8, ty - 15, tx + 8, ty + 1), 300, 520, fill=mixc(light, (185, 195, 121), 0.25), width=2.0)


class ForestSunlight:
    def __init__(self):
        self.base = self._build_base()
        rng = random.Random(4441)
        # (x1,y1,x2,y2,x3,y3,x4,y4, alpha, phase)
        self.beams = [
            (703, 79, 724, 86, 610, 575, 444, 575, 13.0, 0.0),
            (692, 82, 713, 88, 354, 575, 164, 575, 10.0, 1.2),
            (686, 88, 701, 92, 98, 575, -88, 575, 7.5, 2.4),
            (722, 86, 737, 94, 800, 575, 650, 575, 9.0, 3.5),
            (705, 82, 715, 85, 536, 575, 446, 575, 11.0, 4.4),
        ]
        self.pollen = []
        for _ in range(86):
            self.pollen.append((
                rng.uniform(70, 900), rng.uniform(135, 505), rng.uniform(0, math.tau),
                rng.uniform(1.0, 3.0), rng.uniform(-3.6, 4.6), rng.uniform(-3.8, -0.7),
                rng.uniform(5, 15), rng.uniform(4, 12), rng.uniform(0.8, 1.8),
            ))
        self.leaves = []
        leaf_defs = [
            (118, 32, 15, 0.2, 23, 25, 13, (220, 170, 73), 1.10, 5.0, 0.4),
            (303, 68, 18, 1.5, 27, 23, 12, (205, 128, 64), -1.40, 7.0, 2.0),
            (495, 25, 20, 2.8, 22, 22, 11, (228, 187, 91), 1.50, -3.0, 0.9),
            (624, 48, 17, 4.0, 26, 24, 12, (155, 165, 80), -1.20, 6.0, 1.9),
            (782, 25, 16, 5.1, 24, 22, 11, (219, 151, 67), 1.30, -5.0, 0.2),
            (868, 92, 15, 0.9, 29, 24, 12, (222, 177, 79), -1.60, 5.0, 1.3),
            (351, 146, 19, 3.3, 30, 22, 11, (196, 158, 77), 1.05, -2.0, 2.4),
            (571, 126, 16, 5.8, 32, 23, 12, (211, 127, 70), -1.25, 4.0, 0.8),
        ]
        for x0, y0, amp, ph, fall, ln, wd, col, spin, drift, base_ang in leaf_defs:
            self.leaves.append((x0, y0, amp, ph, fall, ln, wd, col, spin, drift, base_ang))

    def _build_base(self) -> Image.Image:
        img = new_frame([(0.0, (19, 66, 71)), (0.28, (47, 106, 100)), (0.56, (107, 148, 122)),
                         (0.76, (178, 186, 128)), (0.90, (95, 128, 82)), (1.0, (28, 67, 50))])
        a = Art(img)
        # warm clearing and sun high on the right
        draw_glow(img, 705, 92, 330, 292, (247, 214, 146), strength=142, power=1.8)
        draw_glow(img, 705, 92, 150, 140, (255, 237, 178), strength=125, power=2.1)
        a = Art(img)
        a.circle(705, 92, 27.0, fill=(255, 243, 182))
        a.circle(700, 86, 19.0, fill=(255, 251, 218, 160))

        # ---- farthest trunks + canopy silhouettes ----
        far_cols = [(75, 127, 109), (84, 136, 116), (67, 118, 104)]
        for i, (x, top, base, wb, wt, lean) in enumerate([
            (55, 38, 470, 19, 10, -9), (137, 70, 462, 15, 9, 7), (224, 26, 454, 19, 11, -12),
            (315, 58, 470, 14, 9, 10), (410, 14, 457, 17, 10, 6), (500, 68, 460, 15, 9, -8),
            (587, 34, 464, 20, 11, 8), (681, 60, 458, 14, 8, -5), (880, 48, 464, 18, 10, 10),
            (936, 30, 476, 14, 8, -6),
        ]):
            draw_trunk_shape(a, x, top, base, wb, wt, lean, far_cols[i % 3], 110 + i, alpha=225)
            a.line([(x, top + 70), (x - 23, top + 29)], fill=rgba(far_cols[i % 3], 190), width=4.0)
            a.line([(x + 2, top + 102), (x + 28, top + 65)], fill=rgba(far_cols[i % 3], 185), width=3.0)
        far_palette = [(44, 96, 88), (59, 111, 95), (76, 126, 104), (96, 142, 112)]
        for cx, cy, rx, ry, seed in [(25, 27, 153, 67, 201), (177, 38, 117, 52, 202),
                                      (320, 23, 131, 57, 203), (466, 34, 123, 52, 204),
                                      (565, 22, 100, 40, 205), (743, 6, 150, 37, 206),
                                      (886, 42, 116, 63, 207), (22, 170, 73, 53, 208),
                                      (942, 217, 77, 61, 209)]:
            draw_foliage_cluster(a, cx, cy, rx, ry, seed, far_palette, count=31,
                                 leaf_size=(10, 18), alpha=230)
        # luminous mist between the far and middle rows
        draw_glow(img, 500, 336, 560, 96, (207, 220, 167), strength=58, power=1.65)
        draw_glow(img, 690, 280, 200, 110, (246, 222, 159), strength=44, power=1.9)
        a = Art(img)

        # ---- middle trunks, branches, leafy canopies ----
        mid_specs = [(132, -20, 492, 31, 20, -12, 301), (302, 2, 480, 24, 16, 8, 302),
                     (512, -30, 490, 26, 17, 5, 303), (742, -20, 482, 27, 17, -7, 304),
                     (862, -5, 494, 24, 16, 10, 305)]
        mid_cols = [(29, 80, 69), (27, 75, 67), (30, 83, 70), (28, 79, 68), (31, 82, 70)]
        mid_hi = [(48, 102, 79), (45, 96, 77), (51, 105, 80), (48, 100, 79), (50, 101, 78)]
        for i, (x, top, base, wb, wt, lean, seed) in enumerate(mid_specs):
            # spreading limbs
            bcol = mid_cols[i]
            if x == 132:
                a.line([(130, 157), (92, 111), (68, 85)], fill=bcol, width=11.0)
                a.line([(131, 118), (165, 86), (200, 64)], fill=bcol, width=9.0)
            elif x == 302:
                a.line([(304, 166), (270, 117), (238, 86)], fill=bcol, width=10.0)
                a.line([(305, 131), (343, 99), (374, 78)], fill=bcol, width=8.5)
            elif x == 512:
                a.line([(513, 154), (478, 110), (447, 78)], fill=bcol, width=10.0)
                a.line([(514, 147), (548, 119), (580, 97)], fill=bcol, width=8.0)
            elif x == 742:
                a.line([(743, 158), (777, 121), (811, 90)], fill=bcol, width=10.5)
                a.line([(741, 178), (716, 143), (697, 118)], fill=bcol, width=7.0)
            elif x == 862:
                a.line([(863, 163), (893, 121), (920, 91)], fill=bcol, width=9.5)
                a.line([(861, 190), (830, 151), (801, 122)], fill=bcol, width=7.5)
            draw_trunk_shape(a, x, top, base, wb, wt, lean, mid_cols[i], seed,
                             highlight=mid_hi[i], alpha=255)
            # roots flaring onto the clearing floor
            a.polygon([(x - wb * 0.5, base - 42), (x - wb * 0.95, base), (x - wb * 0.2, base - 4)],
                      fill=mid_cols[i])
            a.polygon([(x + wb * 0.5, base - 42), (x + wb * 0.95, base), (x + wb * 0.2, base - 4)],
                      fill=mid_cols[i])
        mid_palette = [(24, 75, 61), (36, 92, 67), (51, 111, 73), (71, 129, 78), (92, 143, 83)]
        for cx, cy, rx, ry, seed in [(36, 93, 141, 72, 401), (205, 80, 130, 66, 402),
                                      (397, 103, 125, 62, 403), (566, 58, 104, 44, 404),
                                      (827, 78, 84, 44, 405), (950, 189, 99, 70, 406),
                                      (16, 246, 64, 70, 407)]:
            draw_foliage_cluster(a, cx, cy, rx, ry, seed, mid_palette, count=42,
                                 leaf_size=(11, 21), alpha=248)
        # scattered single leaves catching light in the sun gap edges
        for lx, ly, la, ll, lc in ((649, 75, -0.6, 19, (120, 157, 87)), (656, 43, 0.3, 17, (98, 140, 83)),
                                   (744, 32, 0.9, 18, (127, 161, 91)), (757, 63, 2.5, 20, (103, 146, 86)),
                                   (671, 145, -1.2, 16, (90, 136, 81)), (760, 146, 0.4, 18, (95, 140, 82))):
            a.polygon(leaf_polygon(lx, ly, ll, ll * 0.44, la), fill=lc)

        # ---- clearing floor: gradient moss, winding path, stones ----
        def ground_y(x: float) -> float:
            return 466.0 + 6.0 * math.sin(x * 0.012 + 0.5) + 3.5 * math.sin(x * 0.03 + 1.2)

        gw, gh, gy0 = 960.0, 80.0, 462.0
        gpanel = gradient_panel([(0.0, (83, 115, 68)), (0.34, (53, 94, 61)),
                                 (0.72, (35, 78, 55)), (1.0, (19, 57, 43))], gw, gh)
        gtop = [(x, ground_y(x) - gy0) for x in range(0, 961, 20)]
        gm = polygon_mask(gtop + [(960, gh), (0, gh)], gw, gh)
        a.paste(gpanel, 0, gy0, gm)
        # soft mossy hummocks
        for hx, hy, hrx, hry, hc in ((220, 497, 170, 20, (66, 103, 67, 85)), (720, 504, 185, 20, (66, 105, 66, 80)),
                                      (460, 482, 130, 14, (95, 125, 78, 55))):
            a.ellipse((hx - hrx, hy - hry, hx + hrx, hy + hry), fill=hc)
        # winding footpath, wide at the bottom and narrowing into the sun
        left_side = [(326, 546), (384, 526), (416, 507), (448, 487), (474, 472), (491, 460)]
        right_side = [(509, 460), (518, 470), (533, 487), (554, 507), (594, 528), (644, 546)]
        a.polygon(left_side + right_side, fill=(180, 146, 90))
        a.polygon([(448, 487), (474, 472), (491, 460), (509, 460), (518, 470), (495, 481),
                   (475, 496), (456, 514), (407, 540), (367, 545)], fill=(207, 170, 108, 150))
        a.polygon([(326, 546), (384, 526), (416, 507), (448, 487), (456, 494), (424, 519),
                   (391, 541), (367, 548)], fill=(124, 99, 71, 150))
        a.line([(491, 460), (474, 472), (448, 487), (416, 507), (384, 526), (326, 546)],
               fill=(93, 77, 57, 155), width=1.7)
        a.line([(509, 460), (518, 470), (533, 487), (554, 507), (594, 528), (644, 546)],
               fill=(235, 204, 141, 130), width=1.8)
        for px, py, prx, pry, pal in ((498, 480, 23, 6, 70), (488, 512, 36, 9, 55), (521, 533, 42, 9, 45),
                                      (462, 470, 14, 4, 75), (367, 537, 20, 5, 40)):
            a.ellipse((px - prx, py - pry, px + prx, py + pry), fill=(255, 229, 165, pal))
        # stepping stones and little edge stones
        for sx, sy, srx, sry, col in ((470, 481, 10, 3.5, (150, 139, 104)), (496, 506, 14, 4.5, (146, 136, 103)),
                                      (520, 529, 16, 5.0, (138, 126, 95)), (432, 506, 8, 3.0, (145, 134, 102)),
                                      (570, 504, 9, 3.2, (115, 118, 89)), (372, 512, 8, 3.1, (117, 120, 92)),
                                      (600, 524, 11, 3.8, (111, 113, 87))):
            a.ellipse((sx - srx, sy - sry, sx + srx, sy + sry), fill=col)
            a.arc((sx - srx, sy - sry, sx + srx, sy + sry), 194, 330, fill=rgba(mixc(col, (240, 218, 158), .4), 130), width=1.1)
        # grass tufts and tiny forest flowers along the verge
        for gx, gy, gh, gc in ((170, 508, 15, (69, 112, 69)), (196, 494, 12, (86, 125, 75)),
                                (677, 500, 16, (76, 116, 71)), (711, 512, 13, (58, 102, 64)),
                                (791, 507, 15, (66, 108, 67)), (255, 497, 13, (80, 118, 70)),
                                (112, 483, 12, (71, 111, 70))):
            for j in range(4):
                a.line([(gx + j * 2.6, gy), (gx + j * 2.6 - 3 + 2 * j, gy - gh + abs(j - 1.5) * 3)],
                       fill=gc, width=1.5)
        for fx, fy, fc in ((184, 498, (239, 224, 164)), (697, 506, (244, 226, 182)),
                           (267, 492, (240, 213, 164)), (786, 515, (245, 227, 188)),
                           (755, 497, (238, 223, 176))):
            a.line([(fx, fy + 11), (fx + 1, fy)], fill=(77, 115, 70), width=1.1)
            for i in range(5):
                an = i * math.tau / 5 + 0.4
                a.circle(fx + 1 + 2.6 * math.cos(an), fy + 2.6 * math.sin(an), 1.8, fill=fc)
            a.circle(fx + 1, fy, 1.5, fill=(226, 174, 88))

        # ---- big foreground trunks framing the view ----
        for x, top, base, wb, wt, lean, seed, col, hi in [
            (20, -20, 558, 83, 55, 9, 501, (22, 53, 46), (46, 82, 61)),
            (956, -20, 558, 90, 62, -10, 502, (22, 54, 47), (48, 84, 63)),
        ]:
            draw_trunk_shape(a, x, top, base, wb, wt, lean, col, seed, highlight=hi)
        # foreground top-corner leaves (deep green, sunlit on their inner edges)
        fore_palette = [(17, 60, 49), (26, 74, 56), (41, 92, 63), (62, 111, 72), (91, 135, 80)]
        draw_foliage_cluster(a, 43, 17, 163, 70, 601, fore_palette, count=56, leaf_size=(14, 27), alpha=252)
        draw_foliage_cluster(a, 905, 14, 170, 68, 602, fore_palette, count=58, leaf_size=(14, 27), alpha=252)
        draw_foliage_cluster(a, 14, 326, 68, 84, 603, fore_palette, count=38, leaf_size=(13, 24), alpha=248)
        draw_foliage_cluster(a, 947, 329, 69, 88, 604, fore_palette, count=39, leaf_size=(13, 24), alpha=248)
        # a few hanging sprays under the top canopy
        for hx, hlen, seed in ((235, 72, 1), (254, 52, 2), (718, 40, 3), (733, 35, 4), (855, 58, 5)):
            a.line([(hx, 35), (hx + 6 * math.sin(seed), 35 + hlen)], fill=(31, 74, 56), width=2.0)
            for k in range(4):
                u = 0.28 + k * 0.20
                ly = 35 + hlen * u
                for s in (-1, 1):
                    a.polygon(leaf_polygon(hx + s * 11, ly, 24, 10, -math.pi / 2 + s * 0.78),
                              fill=(36, 88, 61) if (k + s) % 2 == 0 else (54, 104, 68))
        # ---- foreground ferns ----
        for bx, by, h, lean, seed, col, light in [
            (292, 545, 60, -28, 707, (29, 82, 59), (82, 134, 78)),
            (713, 546, 70, 22, 706, (28, 80, 58), (77, 130, 77)),
            (126, 550, 94, -22, 702, (34, 87, 60), (91, 139, 80)),
            (18, 533, 86, 42, 703, (20, 67, 53), (60, 113, 72)),
            (838, 549, 98, 28, 705, (35, 90, 61), (91, 141, 82)),
            (58, 554, 125, 35, 701, (29, 81, 58), (73, 127, 77)),
            (911, 554, 121, -35, 704, (27, 79, 57), (74, 128, 79)),
        ]:
            draw_fern(a, bx, by, h, lean, seed, col, light)
        return img

    def render(self, t: float) -> Image.Image:
        img = self.base.copy()
        # breathing halo around the sun
        draw_glow(img, 705, 92, 105, 96, (255, 231, 163),
                  strength=int(32 + 15 * math.sin(t * 0.82 + 0.3)), power=2.2)
        a = Art(img)
        # slanting god-rays, softly pulsing
        for x1, y1, x2, y2, x3, y3, x4, y4, alpha, phase in self.beams:
            pulse = 0.76 + 0.24 * math.sin(t * 0.56 + phase) + 0.045 * math.sin(t * 1.7 + phase * 2.0)
            a.polygon([(x1, y1), (x2, y2), (x3, y3), (x4, y4)],
                      fill=(255, 235, 172, int(clamp(alpha * pulse, 0, 255))))
        # brighter narrow cores
        a.polygon([(700, 84), (709, 86), (544, 575), (480, 575)], fill=(255, 240, 188, 9))
        a.polygon([(696, 86), (703, 88), (360, 575), (288, 575)], fill=(255, 239, 184, 7))
        # dappled pools of light across the clearing and path
        for px, py, rx, ry, ph, st in ((496, 503, 172, 28, 0.8, 22), (357, 521, 100, 18, 2.2, 15),
                                        (636, 523, 90, 16, 4.1, 12)):
            draw_glow(img, px, py, rx, ry, (255, 228, 160),
                      strength=int(st * (0.8 + 0.2 * math.sin(t * 0.75 + ph))), power=1.65)
        # drifting pollen motes
        a = Art(img)
        for x0, y0, ph, r, vx, vy, ax, ay, tw in self.pollen:
            x = x0 + vx * (t - 4.0) + ax * math.sin(t * 0.36 + ph)
            y = y0 + vy * t + ay * math.sin(t * 0.31 + ph * 1.6)
            al = 0.35 + 0.65 * (0.5 + 0.5 * math.sin(t * tw * 1.15 + ph * 2.2))
            alpha = int(al * 195)
            if alpha < 8:
                continue
            a.circle(x, y, r * 2.8, fill=(255, 236, 175, int(alpha * 0.18)))
            a.circle(x, y, r, fill=(255, 239, 183, alpha))
            if r > 2.3:
                a.circle(x - r * 0.25, y - r * 0.25, r * 0.45, fill=(255, 252, 226, min(255, alpha + 35)))
        # a few crisp sparkles
        for i, (x0, y0, ph, r, vx, vy, ax, ay, tw) in enumerate(self.pollen[::14]):
            if (0.5 + 0.5 * math.sin(t * tw * 1.15 + ph * 2.2)) < 0.72:
                continue
            x = x0 + vx * (t - 4.0) + ax * math.sin(t * 0.36 + ph)
            y = y0 + vy * t + ay * math.sin(t * 0.31 + ph * 1.6)
            a.line([(x - 5, y), (x + 5, y)], fill=(255, 244, 201, 150), width=0.9)
            a.line([(x, y - 5), (x, y + 5)], fill=(255, 244, 201, 150), width=0.9)
        # falling, tumbling leaves
        for x0, y0, amp, ph, fall, ln, wd, col, spin, drift, base_ang in self.leaves:
            y = ((y0 + fall * t + 55.0) % (H + 100.0)) - 55.0
            x = x0 + drift * (t - 4.0) + amp * math.sin(t * 0.9 + ph)
            ang = base_ang + t * spin + 0.42 * math.sin(t * 1.15 + ph)
            a.polygon(leaf_polygon(x + 2.5, y + 3.5, ln, wd, ang), fill=(16, 44, 36, 65))
            a.polygon(leaf_polygon(x, y, ln, wd, ang), fill=col)
            ca, sa = math.cos(ang), math.sin(ang)
            a.line([(x - ca * ln * 0.42, y - sa * ln * 0.42), (x + ca * ln * 0.50, y + sa * ln * 0.50)],
                   fill=rgba(mixc(col, (255, 242, 190), 0.46), 180), width=1.1)
            # a small side vein to suggest a leaf rather than a chip
            a.line([(x, y), (x - sa * wd * 0.36 + ca * ln * 0.10, y + ca * wd * 0.36 + sa * ln * 0.10)],
                   fill=rgba(mixc(col, (119, 96, 54), 0.35), 135), width=0.9)
        return finish_frame(img)


# ===========================================================================
# Ambient soundtracks — all procedural, stereo, 48 kHz
# ===========================================================================

def _audio_t() -> np.ndarray:
    return np.arange(NSAMP, dtype=np.float64) / SR


def midi_hz(note: float) -> float:
    return 440.0 * (2.0 ** ((note - 69.0) / 12.0))


def _smooth_curve(x: np.ndarray) -> np.ndarray:
    y = np.clip(x, 0.0, 1.0)
    return y * y * (3.0 - 2.0 * y)


def add_pad_span(L: np.ndarray, R: np.ndarray, t: np.ndarray, start: float, dur: float,
                 notes: Sequence[int], amp: float = 0.04, attack: float = 0.7,
                 release: float = 1.4, detune: float = 0.003, harm: float = 0.14,
                 lfo_rate: float = 0.09, lfo_depth: float = 0.10, phase: float = 0.0) -> None:
    a = max(0, int(round(start * SR)))
    b = min(NSAMP, int(round((start + dur) * SR)))
    if b <= a:
        return
    u = t[a:b] - start
    env = _smooth_curve(np.minimum(u / max(0.01, attack), 1.0)) * \
        _smooth_curve(np.minimum((dur - u) / max(0.01, release), 1.0))
    for i, note in enumerate(notes):
        f = midi_hz(note)
        lfo = 1.0 + lfo_depth * np.sin(math.tau * lfo_rate * t[a:b] + phase + i * 0.77)
        pan = clamp(0.5 + 0.27 * math.sin(i * 1.9 + phase + 0.5), 0.16, 0.84)
        gl, gr = math.cos(pan * math.pi / 2.0), math.sin(pan * math.pi / 2.0)
        ph = i * 0.57 + phase
        sl = (np.sin(math.tau * f * (1.0 - detune) * u + ph)
              + harm * 0.62 * np.sin(math.tau * 2.0 * f * (1.0 - detune) * u + ph + 0.3)
              + harm * 0.30 * np.sin(math.tau * 3.0 * f * u + ph + 1.1))
        sr = (np.sin(math.tau * f * (1.0 + detune) * u + ph + 0.37)
              + harm * 0.62 * np.sin(math.tau * 2.0 * f * (1.0 + detune) * u + ph + 0.7)
              + harm * 0.30 * np.sin(math.tau * 3.0 * f * u + ph + 1.5))
        L[a:b] += amp * env * lfo * gl * sl
        R[a:b] += amp * env * lfo * gr * sr


def add_bass_span(L: np.ndarray, R: np.ndarray, t: np.ndarray, start: float, dur: float,
                  note: int, amp: float = 0.05, attack: float = 0.5, release: float = 1.2) -> None:
    a = max(0, int(round(start * SR)))
    b = min(NSAMP, int(round((start + dur) * SR)))
    if b <= a:
        return
    u = t[a:b] - start
    env = _smooth_curve(np.minimum(u / max(0.01, attack), 1.0)) * \
        _smooth_curve(np.minimum((dur - u) / max(0.01, release), 1.0))
    f = midi_hz(note)
    sig = np.sin(math.tau * f * u) + 0.18 * np.sin(math.tau * 2.0 * f * u + 0.2)
    L[a:b] += amp * env * sig
    R[a:b] += amp * env * (sig + 0.06 * np.sin(math.tau * f * 1.002 * u + 0.4))


def add_tone(L: np.ndarray, R: np.ndarray, t: np.ndarray, start: float, dur: float,
             note: float, amp: float = 0.08, pan: float = 0.5, decay: float = 1.0,
             attack: float = 0.012, harm: float = 0.24, kind: str = "bell") -> None:
    a = max(0, int(round(start * SR)))
    b = min(NSAMP, int(round((start + dur) * SR)))
    if b <= a:
        return
    u = t[a:b] - start
    f = midi_hz(note)
    tail = _smooth_curve(np.minimum((dur - u) / 0.10, 1.0))
    if kind == "flute":
        env = (1.0 - np.exp(-u / max(0.005, attack))) * \
            _smooth_curve(np.minimum(u / 0.08, 1.0)) * np.exp(-u / max(0.05, decay * 2.5)) * tail
        phase_mod = 0.006 * f * np.sin(math.tau * 4.8 * u + 0.3)
        sig = (np.sin(math.tau * f * u + phase_mod) + 0.16 * np.sin(math.tau * 2.0 * f * u + 0.4)
               + 0.05 * np.sin(math.tau * 3.0 * f * u + 0.7))
    else:
        env = (1.0 - np.exp(-u / max(0.002, attack))) * np.exp(-u / max(0.05, decay)) * tail
        sig = (np.sin(math.tau * f * u)
               + harm * np.sin(math.tau * 2.004 * f * u + 0.35) * np.exp(-u * 0.72)
               + 0.38 * harm * np.sin(math.tau * 3.012 * f * u + 0.7) * np.exp(-u * 1.35))
    pan = clamp(pan, 0.02, 0.98)
    gl, gr = math.cos(pan * math.pi / 2.0), math.sin(pan * math.pi / 2.0)
    L[a:b] += amp * env * sig * gl
    R[a:b] += amp * env * sig * gr


def add_chirp(L: np.ndarray, R: np.ndarray, t: np.ndarray, start: float, dur: float,
              f0: float, f1: float, amp: float = 0.02, pan: float = 0.5,
              wiggle: float = 0.0) -> None:
    a = max(0, int(round(start * SR)))
    b = min(NSAMP, int(round((start + dur) * SR)))
    if b <= a:
        return
    u = t[a:b] - start
    frac = np.clip(u / dur, 0.0, 1.0)
    f = f0 + (f1 - f0) * frac ** 0.75 + wiggle * np.sin(math.tau * frac * 2.0) * (1 - frac)
    phase = math.tau * np.cumsum(f) / SR
    env = np.sin(math.pi * np.clip(frac, 0, 1)) ** 1.2
    sig = np.sin(phase) + 0.22 * np.sin(2 * phase + 0.4)
    gl, gr = math.cos(pan * math.pi / 2.0), math.sin(pan * math.pi / 2.0)
    L[a:b] += amp * env * sig * gl
    R[a:b] += amp * env * sig * gr


def add_thump(L: np.ndarray, R: np.ndarray, t: np.ndarray, start: float, amp: float = 0.05,
              f_hi: float = 64.0, f_lo: float = 43.0, dur: float = 0.20, pan: float = 0.5) -> None:
    a = max(0, int(round(start * SR)))
    b = min(NSAMP, int(round((start + dur) * SR)))
    if b <= a:
        return
    u = t[a:b] - start
    frac = np.clip(u / dur, 0.0, 1.0)
    f = f_hi + (f_lo - f_hi) * frac
    phase = math.tau * np.cumsum(f) / SR
    env = (1 - np.exp(-u / 0.004)) * np.exp(-u / 0.055) * np.clip((dur - u) / 0.03, 0, 1)
    sig = np.sin(phase) + 0.22 * np.sin(2 * phase + 0.3) * np.exp(-u * 18)
    gl, gr = math.cos(pan * math.pi / 2.0), math.sin(pan * math.pi / 2.0)
    L[a:b] += amp * env * sig * gl
    R[a:b] += amp * env * sig * gr


def add_plip(L: np.ndarray, R: np.ndarray, t: np.ndarray, start: float, freq: float,
             amp: float = 0.02, pan: float = 0.5, decay: float = 0.035) -> None:
    dur = decay * 4.0
    a = max(0, int(round(start * SR)))
    b = min(NSAMP, int(round((start + dur) * SR)))
    if b <= a:
        return
    u = t[a:b] - start
    env = np.exp(-u / decay) * np.clip(u / 0.003, 0, 1)
    sig = np.sin(math.tau * freq * u) * env
    gl, gr = math.cos(pan * math.pi / 2.0), math.sin(pan * math.pi / 2.0)
    L[a:b] += amp * sig * gl
    R[a:b] += amp * sig * gr


def band_noise(seed: int, lo: float, hi: float, order: int = 2) -> np.ndarray:
    """Unit-RMS FFT-shaped noise band (float64, NSAMP samples)."""
    rng = np.random.default_rng(seed)
    x = rng.standard_normal(NSAMP)
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(NSAMP, 1.0 / SR)
    H = np.ones_like(f)
    if lo > 0:
        q = (f / lo) ** order
        H *= q / (1.0 + q)
    if hi > 0:
        H *= 1.0 / (1.0 + (f / hi) ** order)
    H[0] = 0.0
    y = np.fft.irfft(X * H, NSAMP)
    s = float(np.std(y))
    if s > 1e-9:
        y /= s
    return y


def add_noise_bed(L: np.ndarray, R: np.ndarray, seed: int, lo: float, hi: float, amp: float,
                  env: np.ndarray | None = None, order: int = 2) -> None:
    nl = band_noise(seed, lo, hi, order)
    nr = band_noise(seed + 101, lo, hi, order)
    if env is not None:
        nl = nl * env
        nr = nr * env
    L += amp * nl
    R += amp * nr


def finalize_audio(L: np.ndarray, R: np.ndarray, peak: float = 0.70,
                   fade_in: float = 0.14, fade_out: float = 0.40) -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    env = _smooth_curve(np.minimum(t / max(0.001, fade_in), 1.0)) * \
        _smooth_curve(np.minimum((DURATION - t) / max(0.001, fade_out), 1.0))
    L = np.nan_to_num(L) * env
    R = np.nan_to_num(R) * env
    L -= float(np.mean(L))
    R -= float(np.mean(R))
    p = max(float(np.max(np.abs(L))), float(np.max(np.abs(R))), 1e-9)
    # leave a little headroom below the nominal target so the pads stay gentle
    gain = (peak * 0.86) / p
    return L * gain, R * gain


def audio_city_sunrise() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 8.0, 36, amp=0.040, attack=1.0, release=1.8)
    add_pad_span(L, R, t, 0.0, 8.0, [48, 55, 64, 71, 74], amp=0.034, attack=1.2, release=2.2,
                 harm=0.15, phase=0.2)
    add_pad_span(L, R, t, 1.0, 7.0, [60, 67, 72], amp=0.022, attack=1.8, release=2.0,
                 harm=0.10, phase=1.5, lfo_rate=0.06)
    # rising bell arpeggio, loosely tracking the lifting sun
    for tt, note, pan, amp in ((0.8, 72, 0.38, 0.060), (2.0, 76, 0.60, 0.066), (3.2, 79, 0.45, 0.072),
                               (4.4, 83, 0.63, 0.078), (5.6, 86, 0.42, 0.080), (6.7, 84, 0.58, 0.060)):
        add_tone(L, R, t, tt, 2.6, note, amp=amp, pan=pan, decay=1.2, harm=0.22)
    # soft air moving across the rooftops
    wind_env = 0.55 + 0.35 * np.sin(math.tau * 0.12 * t - 0.8) + 0.1 * np.sin(math.tau * 0.27 * t + 1.0)
    add_noise_bed(L, R, 11, 140, 950, 0.020, env=wind_env, order=1)
    return finalize_audio(L, R, 0.68)


def audio_morning_coffee() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 4.3, 41, amp=0.032, attack=0.4, release=0.8)
    add_bass_span(L, R, t, 3.8, 4.2, 38, amp=0.028, attack=0.4, release=0.9)
    add_pad_span(L, R, t, 0.0, 4.4, [53, 57, 60, 64, 69], amp=0.041, attack=0.55, release=1.0,
                 harm=0.14, phase=0.4)
    add_pad_span(L, R, t, 3.8, 4.2, [50, 57, 60, 65, 69], amp=0.039, attack=0.55, release=1.2,
                 harm=0.14, phase=1.3)
    # gentle thumb-piano / kalimba melody
    for tt, note, pan, amp in ((0.55, 72, 0.42, 0.072), (1.25, 76, 0.58, 0.064), (2.0, 79, 0.50, 0.070),
                               (2.75, 76, 0.38, 0.056), (3.55, 74, 0.60, 0.062), (4.3, 77, 0.50, 0.070),
                               (5.15, 81, 0.63, 0.062), (5.95, 76, 0.42, 0.060), (6.75, 72, 0.55, 0.052)):
        add_tone(L, R, t, tt, 2.2, note, amp=amp, pan=pan, decay=0.56, harm=0.26, attack=0.008)
    # tiny wooden shaker ticks, very quiet
    rng = random.Random(204)
    for k in range(34):
        tt = k * 0.25 + 0.14 + rng.uniform(-0.025, 0.025)
        add_plip(L, R, t, tt, rng.uniform(820, 1150), amp=0.010 if k % 2 else 0.015,
                 pan=rng.uniform(0.35, 0.65), decay=0.022)
    # warm, almost-silent room tone and a breath of window air
    room_env = 0.8 + 0.2 * np.sin(math.tau * 0.11 * t)
    add_noise_bed(L, R, 21, 55, 420, 0.016, env=room_env, order=1)
    add_noise_bed(L, R, 22, 1600, 4200, 0.005, env=0.55 + 0.25 * np.sin(math.tau * 0.1 * t + 1.4), order=1)
    return finalize_audio(L, R, 0.70)


def audio_rainy_street() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 4.3, 33, amp=0.050, attack=0.4, release=0.9)
    add_bass_span(L, R, t, 3.7, 4.3, 29, amp=0.045, attack=0.4, release=1.0)
    add_pad_span(L, R, t, 0.0, 4.4, [45, 52, 57, 60, 64], amp=0.036, attack=0.7, release=1.1,
                 harm=0.15, phase=0.1)
    add_pad_span(L, R, t, 3.6, 4.4, [41, 48, 53, 57, 60, 67], amp=0.035, attack=0.8, release=1.3,
                 harm=0.14, phase=1.2)
    # steady soft rain sheet
    rain_env = 0.82 + 0.12 * np.sin(math.tau * 0.13 * t + 0.3) + 0.06 * np.sin(math.tau * 0.31 * t + 1.0)
    add_noise_bed(L, R, 31, 1050, 6800, 0.052, env=rain_env, order=2)
    add_noise_bed(L, R, 32, 280, 1900, 0.026, env=rain_env, order=1)
    # individual drops pinging off awnings and puddles
    rng = random.Random(909)
    for _ in range(58):
        tt = rng.uniform(0.1, 7.82)
        add_plip(L, R, t, tt, rng.uniform(1350, 4400), amp=rng.uniform(0.012, 0.034),
                 pan=rng.uniform(0.08, 0.92), decay=rng.uniform(0.016, 0.048))
    # mellow minor bell motif through the mist
    for tt, note, pan, amp in ((0.75, 76, 0.38, 0.055), (1.85, 72, 0.62, 0.052), (3.0, 74, 0.45, 0.056),
                               (4.15, 69, 0.58, 0.054), (5.35, 72, 0.40, 0.062), (6.45, 76, 0.62, 0.058),
                               (7.2, 74, 0.52, 0.040)):
        add_tone(L, R, t, tt, 2.7, note, amp=amp, pan=pan, decay=1.5, harm=0.20)
    # soft low city wash
    add_noise_bed(L, R, 33, 50, 210, 0.026, env=0.9 + 0.1 * np.sin(math.tau * 0.16 * t), order=1)
    return finalize_audio(L, R, 0.70)


def audio_subway_train() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 4.3, 38, amp=0.042, attack=0.5, release=0.9)
    add_bass_span(L, R, t, 3.7, 4.3, 34, amp=0.040, attack=0.5, release=1.0)
    add_pad_span(L, R, t, 0.0, 4.4, [50, 57, 62, 65, 69], amp=0.033, attack=0.8, release=1.2,
                 harm=0.12, phase=0.3)
    add_pad_span(L, R, t, 3.6, 4.4, [46, 53, 58, 62, 65, 69], amp=0.033, attack=0.8, release=1.3,
                 harm=0.12, phase=1.2)
    # rolling carriage rumble and airiness
    rumble_env = 0.82 + 0.12 * np.sin(math.tau * 0.62 * t) + 0.06 * np.sin(math.tau * 1.3 * t + 1.2)
    add_noise_bed(L, R, 41, 34, 230, 0.070, env=rumble_env, order=1)
    add_noise_bed(L, R, 42, 300, 1600, 0.022, env=0.72 + 0.2 * np.sin(math.tau * 0.21 * t + 0.5), order=1)
    # soft track joint rhythm: strong-weak thump pairs every ~0.64 s
    for k in range(13):
        base = 0.30 + k * 0.64
        if base > 7.75:
            break
        add_thump(L, R, t, base, amp=0.080, f_hi=62, f_lo=42, dur=0.22, pan=0.42)
        if base + 0.32 < 7.9:
            add_thump(L, R, t, base + 0.32, amp=0.046, f_hi=56, f_lo=39, dur=0.18, pan=0.58)
        # a soft metallic tick just after each strong joint
        add_plip(L, R, t, base + 0.035, 980 + 45 * (k % 3), amp=0.018, pan=0.45 + 0.08 * (k % 2), decay=0.032)
    # chime melody through the window
    for tt, note, pan, amp in ((0.8, 74, 0.40, 0.064), (2.1, 77, 0.62, 0.058), (3.45, 81, 0.48, 0.064),
                               (4.8, 74, 0.58, 0.050), (5.95, 77, 0.42, 0.060), (7.0, 81, 0.55, 0.042)):
        add_tone(L, R, t, tt, 2.3, note, amp=amp, pan=pan, decay=1.25, harm=0.22)
    return finalize_audio(L, R, 0.68)


def audio_mountain_sunrise() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 8.0, 38, amp=0.037, attack=1.2, release=2.0)
    add_pad_span(L, R, t, 0.0, 8.0, [50, 57, 62, 66, 69, 73], amp=0.033, attack=1.8, release=2.4,
                 harm=0.13, phase=0.2, lfo_rate=0.06, lfo_depth=0.14)
    add_pad_span(L, R, t, 2.0, 6.0, [64, 69, 74], amp=0.019, attack=1.8, release=2.0,
                 harm=0.10, phase=1.9, lfo_rate=0.07)
    # clear, quietly rising chime arpeggio
    for tt, note, pan, amp in ((0.9, 74, 0.40, 0.052), (2.1, 78, 0.62, 0.058), (3.35, 81, 0.46, 0.064),
                               (4.55, 86, 0.60, 0.068), (5.7, 88, 0.42, 0.056), (6.8, 90, 0.58, 0.050)):
        add_tone(L, R, t, tt, 2.8, note, amp=amp, pan=pan, decay=1.35, harm=0.20, kind="flute" if note < 84 else "bell")
    # thin cold wind and breathy high air
    wind_env = 0.55 + 0.3 * np.sin(math.tau * 0.1 * t - 1.2) + 0.12 * np.sin(math.tau * 0.23 * t + 0.7)
    add_noise_bed(L, R, 51, 95, 780, 0.027, env=wind_env, order=1)
    add_noise_bed(L, R, 52, 1500, 4200, 0.006, env=0.6 + 0.3 * np.sin(math.tau * 0.08 * t + 0.4), order=1)
    return finalize_audio(L, R, 0.69)


def audio_ocean_waves() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 4.3, 43, amp=0.034, attack=0.5, release=0.9)
    add_bass_span(L, R, t, 3.7, 4.3, 45, amp=0.031, attack=0.5, release=1.0)
    add_pad_span(L, R, t, 0.0, 4.4, [48, 55, 59, 62, 66], amp=0.038, attack=0.7, release=1.0,
                 harm=0.13, phase=0.2)
    add_pad_span(L, R, t, 3.6, 4.4, [50, 57, 59, 62, 66, 69], amp=0.035, attack=0.8, release=1.3,
                 harm=0.13, phase=1.2)
    # two main surf swells across eight seconds
    swell = 0.20 + 0.80 * (0.5 + 0.5 * np.sin(math.tau * t / 3.9 - 1.1)) ** 1.7
    foam = 0.16 + 0.84 * (0.5 + 0.5 * np.sin(math.tau * (t - 0.35) / 3.9 - 1.1)) ** 2.6
    add_noise_bed(L, R, 61, 150, 2100, 0.090, env=swell, order=1)
    add_noise_bed(L, R, 62, 1900, 6000, 0.025, env=foam, order=1)
    add_noise_bed(L, R, 63, 55, 330, 0.024, env=0.75 + 0.25 * swell, order=1)
    # buoyant gull-like chime melody
    for tt, note, pan, amp in ((0.7, 79, 0.40, 0.060), (1.7, 83, 0.60, 0.056), (2.7, 86, 0.45, 0.060),
                               (3.75, 83, 0.62, 0.052), (4.8, 81, 0.42, 0.058), (5.8, 79, 0.58, 0.056),
                               (6.7, 83, 0.48, 0.050), (7.3, 86, 0.56, 0.040)):
        add_tone(L, R, t, tt, 2.3, note, amp=amp, pan=pan, decay=1.25, harm=0.22)
    # very distant, soft two-note gull calls
    add_chirp(L, R, t, 2.25, 0.30, 1650, 1310, amp=0.012, pan=0.35, wiggle=90)
    add_chirp(L, R, t, 5.35, 0.27, 1540, 1240, amp=0.010, pan=0.66, wiggle=70)
    return finalize_audio(L, R, 0.70)


def audio_night_city() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 4.3, 33, amp=0.045, attack=0.4, release=0.9)
    add_bass_span(L, R, t, 3.7, 4.3, 29, amp=0.041, attack=0.5, release=1.0)
    add_pad_span(L, R, t, 0.0, 4.4, [45, 52, 55, 60, 64, 67], amp=0.034, attack=0.7, release=1.0,
                 harm=0.16, phase=0.2)
    add_pad_span(L, R, t, 3.6, 4.4, [41, 48, 57, 60, 64, 67], amp=0.033, attack=0.8, release=1.3,
                 harm=0.15, phase=1.2)
    # late-night bell twinkles
    for tt, note, pan, amp in ((0.65, 76, 0.37, 0.060), (1.35, 79, 0.60, 0.055), (2.15, 84, 0.45, 0.058),
                               (2.9, 88, 0.65, 0.050), (3.65, 83, 0.40, 0.056), (4.45, 79, 0.58, 0.054),
                               (5.25, 84, 0.46, 0.058), (6.05, 88, 0.62, 0.048), (6.75, 86, 0.42, 0.048),
                               (7.3, 79, 0.55, 0.038)):
        add_tone(L, R, t, tt, 2.2, note, amp=amp, pan=pan, decay=0.85, harm=0.18)
    # distant traffic hush, with slowly breathing bands
    hush_env = 0.78 + 0.14 * np.sin(math.tau * 0.11 * t + 0.8) + 0.08 * np.sin(math.tau * 0.27 * t + 2.0)
    add_noise_bed(L, R, 71, 45, 360, 0.034, env=hush_env, order=1)
    add_noise_bed(L, R, 72, 380, 1500, 0.010, env=0.65 + 0.2 * np.sin(math.tau * 0.16 * t), order=1)
    # a very soft subway-like hum far below the street
    hum = np.sin(math.tau * 58.0 * t) * (0.6 + 0.4 * np.sin(math.tau * 0.08 * t + 1.0))
    L += 0.012 * hum
    R += 0.012 * hum
    return finalize_audio(L, R, 0.70)


def audio_forest_sunlight() -> tuple[np.ndarray, np.ndarray]:
    t = _audio_t()
    L = np.zeros(NSAMP)
    R = np.zeros(NSAMP)
    add_bass_span(L, R, t, 0.0, 4.4, 41, amp=0.034, attack=0.6, release=0.9)
    add_bass_span(L, R, t, 3.8, 4.2, 43, amp=0.031, attack=0.6, release=1.0)
    add_pad_span(L, R, t, 0.0, 4.4, [41, 48, 53, 57, 60, 64], amp=0.036, attack=0.8, release=1.2,
                 harm=0.16, phase=0.2)
    add_pad_span(L, R, t, 3.8, 4.2, [43, 50, 55, 59, 62, 67], amp=0.035, attack=0.8, release=1.3,
                 harm=0.15, phase=1.2)
    # sun-dappled chime phrase
    for tt, note, pan, amp in ((0.65, 77, 0.40, 0.059), (1.5, 81, 0.60, 0.056), (2.35, 84, 0.47, 0.060),
                               (3.2, 86, 0.64, 0.052), (4.1, 81, 0.42, 0.056), (5.0, 84, 0.57, 0.054),
                               (5.85, 86, 0.45, 0.054), (6.75, 84, 0.62, 0.050), (7.3, 77, 0.48, 0.038)):
        add_tone(L, R, t, tt, 2.4, note, amp=amp, pan=pan, decay=1.15, harm=0.22)
    # leaf-rustle bed
    rustle_env = 0.66 + 0.22 * np.sin(math.tau * 0.17 * t + 0.4) + 0.12 * np.sin(math.tau * 0.46 * t + 1.3)
    add_noise_bed(L, R, 81, 550, 4200, 0.027, env=rustle_env, order=1)
    add_noise_bed(L, R, 82, 90, 520, 0.024, env=0.8 + 0.2 * np.sin(math.tau * 0.1 * t), order=1)
    # small birds answering from different sides of the clearing
    rng = random.Random(808)
    chirp_starts = (1.0, 1.34, 2.75, 3.02, 4.32, 4.7, 5.65, 6.1, 6.35, 7.0)
    for i, tt in enumerate(chirp_starts):
        f0 = rng.uniform(1850, 2450)
        f1 = f0 + rng.choice((-420, -300, 280, 390))
        dur = rng.uniform(0.11, 0.19)
        pan = rng.choice((0.22, 0.34, 0.62, 0.78))
        add_chirp(L, R, t, tt, dur, f0, f1, amp=0.024 if i % 3 else 0.031, pan=pan, wiggle=120)
        if i in (2, 5, 8):
            add_chirp(L, R, t, tt + dur + 0.055, dur * 0.82, f0 * 0.94, f1 + 180, amp=0.022, pan=pan, wiggle=95)
    return finalize_audio(L, R, 0.69)


AUDIO_BUILDERS: dict[str, Callable[[], tuple[np.ndarray, np.ndarray]]] = {
    "city_sunrise": audio_city_sunrise,
    "morning_coffee": audio_morning_coffee,
    "rainy_street": audio_rainy_street,
    "subway_train": audio_subway_train,
    "mountain_sunrise": audio_mountain_sunrise,
    "ocean_waves": audio_ocean_waves,
    "night_city": audio_night_city,
    "forest_sunlight": audio_forest_sunlight,
}


def write_wav(path: Path, L: np.ndarray, R: np.ndarray) -> None:
    pcm = np.empty((NSAMP, 2), dtype="<i2")
    pcm[:, 0] = np.clip(np.round(L * 32767.0), -32768, 32767).astype(np.int16)
    pcm[:, 1] = np.clip(np.round(R * 32767.0), -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())


# ===========================================================================
# Clip registry, FFmpeg pipe, worker-subprocess driver, CLI
# ===========================================================================

SCENE_CLASSES: dict[str, type] = {
    "city_sunrise": CitySunrise,
    "morning_coffee": MorningCoffee,
    "rainy_street": RainyStreet,
    "subway_train": SubwayTrain,
    "mountain_sunrise": MountainSunrise,
    "ocean_waves": OceanWaves,
    "night_city": NightCity,
    "forest_sunlight": ForestSunlight,
}


def resolve_ffmpeg(cli_value: str | None = None) -> str:
    if cli_value:
        return cli_value
    env_value = os.environ.get("PRECUT_FFMPEG")
    if env_value:
        return env_value
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise FileNotFoundError(
        "FFmpeg was not found. Pass --ffmpeg PATH or set PRECUT_FFMPEG."
    )


def build_ffmpeg_command(ffmpeg: str, wav_path: Path, out_path: Path,
                         x264_threads: int = 2) -> list[str]:
    """Command that reads raw RGB24 frames from stdin and muxes the WAV."""
    return [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-video_size", f"{W}x{H}",
        "-framerate", str(FPS), "-i", "pipe:0",
        "-i", str(wav_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.0",
        "-threads", str(max(1, int(x264_threads))),
        "-r", str(FPS), "-frames:v", str(NFRAMES),
        "-c:a", "aac", "-b:a", "192k", "-ar", str(SR), "-ac", "2",
        "-t", f"{DURATION:.3f}", "-movflags", "+faststart",
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-color_range", "tv",
        "-metadata", f"title=PreCut synthetic demo - {out_path.stem}",
        "-metadata", "comment=Fully procedural synthetic animation; Pillow + numpy + FFmpeg; not real footage.",
        "-metadata", f"description=Synthetic PreCut demo clip ({out_path.stem}); carries a persistent SYNTHETIC DEMO corner label.",
        str(out_path),
    ]


def render_clip(job: tuple[str, str, str, int]) -> dict:
    """Render one clip: paint 192 frames, synthesize audio, pipe to FFmpeg."""
    stem, out_dir_str, ffmpeg, x264_threads = job
    if stem not in SCENE_CLASSES:
        raise ValueError(f"Unknown clip stem: {stem}")
    t_start = time.perf_counter()
    out_dir = Path(out_dir_str)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{stem}.mp4"
    scene = SCENE_CLASSES[stem]()
    # We create the temp folder ourselves with Path.mkdir: on some Windows
    # sandboxes tempfile.mkdtemp's restrictive ACL prevents the same process
    # from creating a WAV inside it.  A normal uniquely named temp folder works
    # and is cleaned up in the finally block.
    tmp_dir = Path(tempfile.gettempdir()) / f"precut_{stem}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    tmp_dir.mkdir(parents=True, exist_ok=False)
    wav_path = tmp_dir / "ambient.wav"
    try:
        left, right = AUDIO_BUILDERS[stem]()
        write_wav(wav_path, left, right)
        del left, right
        cmd = build_ffmpeg_command(ffmpeg, wav_path, out_path, x264_threads)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE)
        stderr_text = ""
        try:
            for i in range(NFRAMES):
                img = scene.render(i / FPS)
                if img.mode != "RGB":
                    img = img.convert("RGB")
                if img.size != (W, H):
                    raise RuntimeError(f"{stem}: painter returned {img.size}, expected {(W, H)}")
                proc.stdin.write(img.tobytes())
            proc.stdin.close()
            stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            rc = proc.wait()
        except BaseException:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                pass
            try:
                if proc.stderr is not None:
                    proc.stderr.close()
            except Exception:
                pass
            raise
        if rc != 0:
            raise RuntimeError(f"FFmpeg failed for {stem} (exit {rc}):\n{stderr_text.strip()}")
    finally:
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            pass
    if not out_path.is_file() or out_path.stat().st_size < 10_000:
        raise RuntimeError(f"FFmpeg produced no usable file for {stem}: {out_path}")
    return {
        "stem": stem,
        "filename": f"{stem}.mp4",
        "path": str(out_path),
        "bytes": out_path.stat().st_size,
        "seconds": time.perf_counter() - t_start,
        "frames": NFRAMES,
        "size": (W, H),
        "fps": FPS,
        "duration": DURATION,
    }


def _run_worker_subprocesses(jobs: list[tuple[str, str, str, int]], out_dir: Path,
                             workers: int, ffmpeg_cli: str | None,
                             x264_threads: int) -> list[dict]:
    """Run clip jobs in parallel worker subprocesses, collecting JSON results."""
    script = str(Path(__file__).resolve())
    pending = list(jobs)
    running: list[tuple[str, subprocess.Popen]] = []
    by_stem: dict[str, dict] = {}
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    marker = "PRECUT_RESULT "
    try:
        while pending or running:
            while pending and len(running) < workers:
                stem, out_dir_str, ffmpeg, threads = pending.pop(0)
                cmd = [sys.executable, script, "--worker", stem, "--out", out_dir_str,
                       "--x264-threads", str(threads)]
                if ffmpeg_cli:
                    cmd += ["--ffmpeg", ffmpeg_cli]
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8", errors="replace", env=env)
                running.append((stem, proc))
            finished = False
            for idx, (stem, proc) in enumerate(running):
                rc = proc.poll()
                if rc is None:
                    continue
                out, err = proc.communicate()
                running.pop(idx)
                if rc != 0:
                    raise RuntimeError(f"Worker for {stem} failed (exit {rc}):\n{err.strip()[-3000:]}")
                result = None
                for line in out.splitlines():
                    if line.startswith(marker):
                        result = json.loads(line[len(marker):])
                if not isinstance(result, dict) or result.get("stem") != stem:
                    raise RuntimeError(f"Worker for {stem} returned no usable result.\nstdout: {out[-1000:]}\nstderr: {err[-1000:]}")
                by_stem[stem] = result
                finished = True
                break
            if not finished:
                time.sleep(0.12)
    finally:
        for _, proc in running:
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
    return [by_stem[stem] for stem, _, _, _ in jobs]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate eight fully synthetic PreCut demo clips (960x540, 24 fps, 8 s, AAC stereo).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help="Output folder for the eight MP4 files")
    parser.add_argument("--ffmpeg", default=None,
                        help="Path to ffmpeg executable (otherwise PRECUT_FFMPEG or PATH)")
    parser.add_argument("--workers", type=int, default=min(6, max(1, os.cpu_count() or 1)),
                        help="Number of parallel clip worker subprocesses")
    parser.add_argument("--x264-threads", type=int, default=2,
                        help="Encoder threads per clip")
    parser.add_argument("--only", nargs="+", choices=CLIP_STEMS, metavar="STEM",
                        help="Render only these stems (default: all eight)")
    parser.add_argument("--list", action="store_true", help="List clip stems and exit")
    parser.add_argument("--worker", metavar="STEM", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.list:
        for stem in CLIP_STEMS:
            print(stem)
        return 0

    if args.worker:
        # Internal worker entry point used by --workers > 1.  A small
        # subprocess-based pool is used instead of multiprocessing.Pool: on
        # Windows the latter needs named pipes, which some locked-down
        # sandboxes refuse, while anonymous child-process pipes work fine.
        try:
            if args.worker not in SCENE_CLASSES:
                raise ValueError(f"Unknown worker stem: {args.worker}")
            ffmpeg = resolve_ffmpeg(args.ffmpeg)
            res = render_clip((args.worker, str(Path(args.out).resolve()), ffmpeg, args.x264_threads))
            print("PRECUT_RESULT " + json.dumps(res, ensure_ascii=True), flush=True)
            return 0
        except Exception:
            traceback.print_exc()
            return 1

    ffmpeg = resolve_ffmpeg(args.ffmpeg)
    if not (Path(ffmpeg).is_file() or shutil.which(ffmpeg)):
        print(f"FFmpeg not found: {ffmpeg}", file=sys.stderr)
        return 2
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stems = list(dict.fromkeys(args.only or CLIP_STEMS))
    jobs = [(stem, str(out_dir), ffmpeg, args.x264_threads) for stem in stems]
    workers = max(1, min(int(args.workers), len(jobs)))
    wall_start = time.perf_counter()
    print(f"PreCut synthetic demo media: {len(stems)} clip(s) -> {out_dir}", flush=True)
    print(f"Format: {W}x{H}, {FPS} fps, {DURATION:.1f} s, H.264/yuv420p CRF 19 preset veryfast, AAC stereo {SR} Hz",
          flush=True)
    try:
        if workers == 1:
            results = [render_clip(job) for job in jobs]
        else:
            print(f"Rendering with {workers} worker subprocess(es)...", flush=True)
            results = _run_worker_subprocesses(jobs, out_dir, workers, args.ffmpeg, args.x264_threads)
    except Exception as exc:
        print(f"Generation failed: {exc}", file=sys.stderr, flush=True)
        return 1
    for res in results:
        print(f"[ok] {res['filename']:<22} {res['bytes']:>10,d} bytes  "
              f"{res['seconds']:5.1f}s  -> {res['path']}", flush=True)
    wall = time.perf_counter() - wall_start
    print(f"Done: {len(results)} clip(s) in {wall:.1f}s (wall clock).", flush=True)
    print("All clips are fully synthetic procedural illustrations, not real footage.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
