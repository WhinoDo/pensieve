"""Deterministically generate the unified Pensieve desktop and web icon suite.

Design: "Pensieve Radix Tree" (盆中思绪树 · 定稿 A) in dual palettes:
- Dark  ("曜石青玉琥珀", default): Warm Obsidian tile (#282E2C -> #101413), carved ivory
  basin & trunk (#ECEAE2 / #F6F5EF), pure solid jade liquid meniscus (#2DD4BF), jade growth
  branch (#38E8D5), and breakthrough amber apex (#FBBF24).
- Light ("暖亚麻墨玉", opt-in): Warm Linen tile (#FDFBF6 -> #E7E0CE), charcoal ink basin &
  trunk (#232A28 / #1D2321), pure solid jade liquid meniscus & growth branch (#0D9488), and
  deep amber apex (#D97706), preserving identical symmetric negative-space isolation.

Outputs (zero third-party Python dependencies; reproducible on macOS, Linux, and Windows):
- crates/pensieve-desktop/icons/icon.svg / icon-light.svg         (1024x1024 vector masters)
- crates/pensieve-desktop/icons/icon.png / icon-light.png         (1024x1024 Apple-HIG squircle PNGs)
- crates/pensieve-desktop/icons/icon.icns / icon-light.icns       (macOS 16..1024 multi-res bundles)
- crates/pensieve-desktop/icons/icon.ico / icon-light.ico         (Windows 16..256 multi-res bundles)
- frontend/public/favicon.svg / favicon-light.svg                 (32x32 optical-hinted tab icons)
"""

from __future__ import annotations

import argparse
import math
import struct
import zlib
from pathlib import Path
from typing import Literal, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_BUILD = ROOT / "crates" / "pensieve-desktop" / "icons"
FRONTEND_PUBLIC = ROOT / "frontend" / "public"

IconVariant = Literal["dark", "light"]

# Canonical 256-space squircle tile bounds: width = 228, center = 128
_SRC_CENTER = 128.0
_SRC_TILE_SIZE = 228.0

RGB = tuple[float, float, float]


class _IconPalette(NamedTuple):
    name: IconVariant
    bg0_hex: str
    bg1_hex: str
    bg2_hex: str
    crown_hex: str
    crown_alpha: float
    rim_top_hex: str
    rim_top_alpha: float
    rim_bot_hex: str
    rim_bot_alpha: float
    trunk_hex: str
    basin_hex: str
    basin_lip_hex: str
    basin_lip_alpha: float
    liquid_hex: str
    teal_br_hex: str
    node_ivory_hex: str
    node_teal_hex: str
    node_apex_hex: str
    bg0: RGB
    bg1: RGB
    bg2: RGB
    crown_glow: RGB
    rim_top: RGB
    rim_bot: RGB
    trunk: RGB
    basin: RGB
    basin_lip: RGB
    liquid: RGB
    teal_br: RGB
    node_ivory: RGB
    node_teal: RGB
    node_apex: RGB
    shadow_rgb: RGB
    shadow_alpha: float
    enable_node_halos: bool
    spec_boost: float


DARK_PALETTE = _IconPalette(
    name="dark",
    bg0_hex="#282E2C",
    bg1_hex="#191E1D",
    bg2_hex="#101413",
    crown_hex="#F59E0B",
    crown_alpha=0.16,
    rim_top_hex="#F6F5F0",
    rim_top_alpha=0.34,
    rim_bot_hex="#2DD4BF",
    rim_bot_alpha=0.14,
    trunk_hex="#F6F5EF",
    basin_hex="#ECEAE2",
    basin_lip_hex="#FFFFFF",
    basin_lip_alpha=0.44,
    liquid_hex="#2DD4BF",
    teal_br_hex="#38E8D5",
    node_ivory_hex="#FAF9F5",
    node_teal_hex="#4EEADB",
    node_apex_hex="#FBBF24",
    bg0=(40.0, 46.0, 44.0),
    bg1=(25.0, 30.0, 29.0),
    bg2=(16.0, 20.0, 19.0),
    crown_glow=(245.0, 158.0, 11.0),
    rim_top=(246.0, 245.0, 240.0),
    rim_bot=(45.0, 212.0, 191.0),
    trunk=(246.0, 245.0, 239.0),
    basin=(236.0, 234.0, 226.0),
    basin_lip=(255.0, 255.0, 255.0),
    liquid=(45.0, 212.0, 191.0),
    teal_br=(56.0, 232.0, 213.0),
    node_ivory=(250.0, 249.0, 245.0),
    node_teal=(78.0, 234.0, 219.0),
    node_apex=(251.0, 191.0, 36.0),
    shadow_rgb=(10.0, 14.0, 13.0),
    shadow_alpha=0.25,
    enable_node_halos=True,
    spec_boost=15.0,
)

LIGHT_PALETTE = _IconPalette(
    name="light",
    bg0_hex="#FDFBF6",
    bg1_hex="#F4EFE3",
    bg2_hex="#E7E0CE",
    crown_hex="#D97706",
    crown_alpha=0.10,
    rim_top_hex="#FFFFFF",
    rim_top_alpha=0.92,
    rim_bot_hex="#1E2422",
    rim_bot_alpha=0.15,
    trunk_hex="#1D2321",
    basin_hex="#232A28",
    basin_lip_hex="#3F4B47",
    basin_lip_alpha=0.42,
    liquid_hex="#0D9488",
    teal_br_hex="#0D9488",
    node_ivory_hex="#1D2321",
    node_teal_hex="#0D9488",
    node_apex_hex="#D97706",
    bg0=(253.0, 251.0, 246.0),
    bg1=(244.0, 239.0, 227.0),
    bg2=(231.0, 224.0, 206.0),
    crown_glow=(217.0, 119.0, 6.0),
    rim_top=(255.0, 255.0, 255.0),
    rim_bot=(30.0, 36.0, 34.0),
    trunk=(29.0, 35.0, 33.0),
    basin=(35.0, 42.0, 40.0),
    basin_lip=(63.0, 75.0, 71.0),
    liquid=(13.0, 148.0, 136.0),
    teal_br=(13.0, 148.0, 136.0),
    node_ivory=(29.0, 35.0, 33.0),
    node_teal=(13.0, 148.0, 136.0),
    node_apex=(217.0, 119.0, 6.0),
    shadow_rgb=(28.0, 26.0, 22.0),
    shadow_alpha=0.22,
    enable_node_halos=False,
    spec_boost=12.0,
)

PALETTES: dict[IconVariant, _IconPalette] = {
    "dark": DARK_PALETTE,
    "light": LIGHT_PALETTE,
}


def _resolve_palette(variant: IconVariant) -> _IconPalette:
    palette = PALETTES.get(variant)
    if palette is None:
        raise ValueError(f"variant must be 'dark' or 'light', got {variant!r}")
    return palette


def _clamp01(value: float) -> float:
    if value <= 0.0:
        return 0.0
    if value >= 1.0:
        return 1.0
    return value


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge0 == edge1:
        return 1.0 if x >= edge1 else 0.0
    t = _clamp01((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _blend_over(
    dst_r: float,
    dst_g: float,
    dst_b: float,
    dst_a: float,
    src_r: float,
    src_g: float,
    src_b: float,
    src_a: float,
) -> tuple[float, float, float, float]:
    """Alpha-composite straight-alpha src over straight-alpha dst."""
    if src_a <= 0.0:
        return dst_r, dst_g, dst_b, dst_a
    if src_a >= 1.0 or dst_a <= 0.0:
        return src_r, src_g, src_b, src_a
    inv = 1.0 - src_a
    out_a = src_a + dst_a * inv
    if out_a <= 1e-6:
        return 0.0, 0.0, 0.0, 0.0
    out_r = (src_r * src_a + dst_r * dst_a * inv) / out_a
    out_g = (src_g * src_a + dst_g * dst_a * inv) / out_a
    out_b = (src_b * src_a + dst_b * dst_a * inv) / out_a
    return out_r, out_g, out_b, out_a


def _quad_to_cubic(
    p0: tuple[float, float],
    q1: tuple[float, float],
    p2: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    """Exact degree elevation from quadratic Bezier (p0, q1, p2) to cubic Bezier."""
    c1 = (p0[0] + (2.0 / 3.0) * (q1[0] - p0[0]), p0[1] + (2.0 / 3.0) * (q1[1] - p0[1]))
    c2 = (p2[0] + (2.0 / 3.0) * (q1[0] - p2[0]), p2[1] + (2.0 / 3.0) * (q1[1] - p2[1]))
    return p0, c1, c2, p2


def _sample_cubic_xy(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int,
    *,
    include_start: bool = True,
) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    start_i = 0 if include_start else 1
    for i in range(start_i, steps + 1):
        t = i / steps
        inv = 1.0 - t
        b0 = inv * inv * inv
        b1 = 3.0 * inv * inv * t
        b2 = 3.0 * inv * t * t
        b3 = t * t * t
        x = b0 * p0[0] + b1 * p1[0] + b2 * p2[0] + b3 * p3[0]
        y = b0 * p0[1] + b1 * p1[1] + b2 * p2[1] + b3 * p3[1]
        pts.append((x, y))
    return pts


class _PolyContour(NamedTuple):
    edges: list[tuple[float, float, float, float, float, float, float]]
    xmin: float
    ymin: float
    xmax: float
    ymax: float


def _precompute_closed_poly(pts: list[tuple[float, float]]) -> _PolyContour:
    """Precompute closed polygon edges and AABB for exact 2D Signed Distance Field."""
    edges: list[tuple[float, float, float, float, float, float, float]] = []
    n = len(pts)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        dx = bx - ax
        dy = by - ay
        len2 = dx * dx + dy * dy
        if len2 <= 1e-10:
            continue
        edges.append((ax, ay, bx, by, dx, dy, 1.0 / len2))
    return _PolyContour(edges, min(xs), min(ys), max(xs), max(ys))


def _sdf_closed_poly(px: float, py: float, poly: _PolyContour) -> float:
    """Exact Euclidean signed distance (<0 inside, >0 outside) to a closed polygon."""
    best_d2 = 1e30
    inside = False
    for ax, ay, bx, by, dx, dy, inv_len2 in poly.edges:
        wx = px - ax
        wy = py - ay
        u = (wx * dx + wy * dy) * inv_len2
        if u < 0.0:
            u = 0.0
        elif u > 1.0:
            u = 1.0
        qx = wx - u * dx
        qy = wy - u * dy
        d2 = qx * qx + qy * qy
        if d2 < best_d2:
            best_d2 = d2
        if (ay > py) != (by > py):
            if px < ax + (py - ay) * dx / dy:
                inside = not inside
    dist = math.sqrt(best_d2)
    return -dist if inside else dist


class _StrokeChain(NamedTuple):
    segs: list[tuple[float, float, float, float, float]]
    half_w: float
    xmin: float
    ymin: float
    xmax: float
    ymax: float


def _precompute_stroke(pts: list[tuple[float, float]], half_w: float) -> _StrokeChain:
    segs: list[tuple[float, float, float, float, float]] = []
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    for i in range(len(pts) - 1):
        ax, ay = pts[i]
        bx, by = pts[i + 1]
        dx = bx - ax
        dy = by - ay
        len2 = dx * dx + dy * dy
        inv_len2 = 1.0 / len2 if len2 > 1e-10 else 0.0
        segs.append((ax, ay, dx, dy, inv_len2))
    return _StrokeChain(
        segs,
        half_w,
        min(xs) - half_w,
        min(ys) - half_w,
        max(xs) + half_w,
        max(ys) + half_w,
    )


def _sdf_stroke(px: float, py: float, chain: _StrokeChain) -> float:
    """Signed distance to round-capped, round-joined polyline stroke."""
    best_d2 = 1e30
    for ax, ay, dx, dy, inv_len2 in chain.segs:
        wx = px - ax
        wy = py - ay
        if inv_len2 > 0.0:
            u = (wx * dx + wy * dy) * inv_len2
            if u < 0.0:
                u = 0.0
            elif u > 1.0:
                u = 1.0
        else:
            u = 0.0
        qx = wx - u * dx
        qy = wy - u * dy
        d2 = qx * qx + qy * qy
        if d2 < best_d2:
            best_d2 = d2
    return math.sqrt(best_d2) - chain.half_w


def _build_scaled_scene(
    center_xy: float,
    sym_scale: float,
    palette: _IconPalette,
    *,
    small_hint: bool,
) -> dict[str, object]:
    """Build exact vector contours and strokes mapped from canonical 256-space."""

    def pt(u: float, v: float) -> tuple[float, float]:
        return (
            center_xy + (u - _SRC_CENTER) * sym_scale,
            center_xy + (v - _SRC_CENTER) * sym_scale,
        )

    boost = 1.15 if small_hint else 1.0

    # 1. Sculpted G1-continuous Pensieve shallow basin
    if small_hint:
        b_cubics = [
            (pt(56.0, 181.0), pt(75.0, 191.0), pt(101.0, 196.0), pt(128.0, 196.0), 22),
            (pt(128.0, 196.0), pt(155.0, 196.0), pt(181.0, 191.0), pt(200.0, 181.0), 22),
            (pt(200.0, 181.0), pt(204.8, 178.5), pt(208.5, 183.2), pt(205.2, 187.8), 10),
            (pt(205.2, 187.8), pt(188.0, 209.5), pt(160.0, 216.0), pt(128.0, 216.0), 22),
            (pt(128.0, 216.0), pt(96.0, 216.0), pt(68.0, 209.5), pt(50.8, 187.8), 22),
            (pt(50.8, 187.8), pt(47.5, 183.2), pt(51.2, 178.5), pt(56.0, 181.0), 10),
        ]
    else:
        b_cubics = [
            (pt(58.0, 177.5), pt(76.0, 187.5), pt(101.0, 192.0), pt(128.0, 192.0), 24),
            (pt(128.0, 192.0), pt(155.0, 192.0), pt(180.0, 187.5), pt(198.0, 177.5), 24),
            (pt(198.0, 177.5), pt(202.5, 175.0), pt(206.4, 179.2), pt(203.0, 183.6), 12),
            (pt(203.0, 183.6), pt(186.5, 204.6), pt(159.5, 211.0), pt(128.0, 211.0), 24),
            (pt(128.0, 211.0), pt(96.5, 211.0), pt(69.5, 204.6), pt(53.0, 183.6), 24),
            (pt(53.0, 183.6), pt(49.6, 179.2), pt(53.5, 175.0), pt(58.0, 177.5), 12),
        ]
    basin_pts: list[tuple[float, float]] = []
    for p0, p1, p2, p3, steps in b_cubics:
        basin_pts.extend(_sample_cubic_xy(p0, p1, p2, p3, steps, include_start=False))
    basin_poly = _precompute_closed_poly(basin_pts)

    lip_pts: list[tuple[float, float]] = []
    lip_pts.extend(_sample_cubic_xy(pt(62.0, 179.8), pt(80.0, 189.2), pt(103.0, 193.3), pt(128.0, 193.3), 18))
    lip_pts.extend(
        _sample_cubic_xy(pt(128.0, 193.3), pt(153.0, 193.3), pt(176.0, 189.2), pt(194.0, 179.8), 18, include_start=False)
    )
    basin_lip_stroke = _precompute_stroke(lip_pts, 0.8 * sym_scale)

    # 2. Pure solid jade-green liquid meniscus (0px overlap with trunk or basin)
    if small_hint:
        l_cubics = [
            (pt(82.0, 171.0), pt(96.0, 175.2), pt(112.0, 176.8), pt(128.0, 176.8), 18),
            (pt(128.0, 176.8), pt(144.0, 176.8), pt(160.0, 175.2), pt(174.0, 171.0), 18),
            (pt(174.0, 171.0), pt(177.2, 170.0), pt(179.0, 173.4), pt(176.0, 175.4), 8),
            (pt(176.0, 175.4), pt(161.0, 181.8), pt(145.0, 184.0), pt(128.0, 184.0), 18),
            (pt(128.0, 184.0), pt(111.0, 184.0), pt(95.0, 181.8), pt(80.0, 175.4), 18),
            (pt(80.0, 175.4), pt(77.0, 173.4), pt(78.8, 170.0), pt(82.0, 171.0), 8),
        ]
    else:
        l_cubics = [
            (pt(82.0, 171.2), pt(96.0, 175.8), pt(112.0, 177.4), pt(128.0, 177.4), 20),
            (pt(128.0, 177.4), pt(144.0, 177.4), pt(160.0, 175.8), pt(174.0, 171.2), 20),
            (pt(174.0, 171.2), pt(176.8, 170.3), pt(178.4, 173.2), pt(175.8, 174.9), 10),
            (pt(175.8, 174.9), pt(161.0, 181.2), pt(145.0, 183.4), pt(128.0, 183.4), 20),
            (pt(128.0, 183.4), pt(111.0, 183.4), pt(95.0, 181.2), pt(80.2, 174.9), 20),
            (pt(80.2, 174.9), pt(77.6, 173.2), pt(79.2, 170.3), pt(82.0, 171.2), 10),
        ]
    liquid_pts: list[tuple[float, float]] = []
    for p0, p1, p2, p3, steps in l_cubics:
        liquid_pts.extend(_sample_cubic_xy(p0, p1, p2, p3, steps, include_start=False))
    liquid_poly = _precompute_closed_poly(liquid_pts)

    # 3. Tapered trunk root base
    root_bot_y = 164.2 if small_hint else 168.8
    root_cur_y = 163.0 if small_hint else 167.6
    root_trn_y = 160.5 if small_hint else 165.0
    hw_top = 5.2 * boost
    hw_bot = 7.0 * boost
    root_pts: list[tuple[float, float]] = [
        pt(128.0 - hw_top, 128.0),
        pt(128.0 - hw_bot, root_trn_y),
    ]
    root_pts.extend(
        _sample_cubic_xy(
            pt(128.0 - hw_bot, root_trn_y),
            pt(128.0 - hw_bot - 0.2, root_cur_y),
            pt(128.0 - hw_bot + 1.8, root_bot_y),
            pt(128.0, root_bot_y),
            12,
            include_start=False,
        )
    )
    root_pts.extend(
        _sample_cubic_xy(
            pt(128.0, root_bot_y),
            pt(128.0 + hw_bot - 1.8, root_bot_y),
            pt(128.0 + hw_bot + 0.2, root_cur_y),
            pt(128.0 + hw_bot, root_trn_y),
            12,
            include_start=False,
        )
    )
    root_pts.append(pt(128.0 + hw_top, 128.0))
    root_poly = _precompute_closed_poly(root_pts)

    # 4. Upper main stem
    stem_pts: list[tuple[float, float]] = [pt(128.0, 134.0), pt(128.0, 118.0)]
    stem_pts.extend(
        _sample_cubic_xy(pt(128.0, 118.0), pt(128.0, 104.0), pt(114.0, 96.0), pt(114.0, 80.0), 20, include_start=False)
    )
    stem_pts.append(pt(114.0, 55.0))
    upper_stem = _precompute_stroke(stem_pts, 5.2 * boost * sym_scale)

    # 5. Left bent bough
    lb_pts = _sample_cubic_xy(pt(126.5, 145.5), pt(118.0, 137.5), pt(105.0, 130.5), pt(84.0, 118.0), 20)
    lq0, lq1, lq2, lq3 = _quad_to_cubic(pt(84.0, 118.0), pt(69.0, 109.0), pt(69.0, 95.0))
    lb_pts.extend(_sample_cubic_xy(lq0, lq1, lq2, lq3, 14, include_start=False))
    lb_pts.append(pt(69.0, 86.0))
    left_bough = _precompute_stroke(lb_pts, 4.3 * boost * sym_scale)

    # 6. Right primary bough
    rb_pts = _sample_cubic_xy(pt(129.5, 132.5), pt(138.0, 123.0), pt(149.0, 113.5), pt(160.0, 103.5), 20)
    rq0, rq1, rq2, rq3 = _quad_to_cubic(pt(160.0, 103.5), pt(169.0, 95.0), pt(169.0, 82.0))
    rb_pts.extend(_sample_cubic_xy(rq0, rq1, rq2, rq3, 14, include_start=False))
    rb_pts.append(pt(169.0, 67.0))
    right_bough = _precompute_stroke(rb_pts, 4.4 * boost * sym_scale)

    # 7. Right secondary upward twig
    rt_pts = _sample_cubic_xy(pt(149.0, 113.2), pt(166.0, 114.5), pt(182.0, 110.5), pt(194.0, 99.0), 20)
    right_twig = _precompute_stroke(rt_pts, 3.4 * boost * sym_scale)

    # Right branch gradient projection axis: (128, 133) -> (170, 70)
    gx0, gy0 = pt(128.0, 133.0)
    gx1, gy1 = pt(170.0, 70.0)
    gdx = gx1 - gx0
    gdy = gy1 - gy0
    ginv_len2 = 1.0 / (gdx * gdx + gdy * gdy)

    # 8. Four crystal terminal nodes: (cx, cy, radius, rgb, halo_radius, halo_rgba)
    n_left = pt(69.0, 86.0)
    n_right = pt(169.0, 67.0)
    n_twig = pt(194.0, 99.0)
    n_apex = pt(114.0, 55.0)
    halo_scale = 1.0 if palette.enable_node_halos else 0.0
    nodes = [
        (
            n_left[0],
            n_left[1],
            10.0 * boost * sym_scale,
            palette.node_ivory,
            19.0 * sym_scale,
            (*palette.trunk, 0.16 * halo_scale),
        ),
        (
            n_right[0],
            n_right[1],
            10.6 * boost * sym_scale,
            palette.node_teal,
            21.0 * sym_scale,
            (*palette.teal_br, 0.20 * halo_scale),
        ),
        (
            n_twig[0],
            n_twig[1],
            8.0 * boost * sym_scale,
            palette.node_teal,
            16.0 * sym_scale,
            (*palette.teal_br, 0.16 * halo_scale),
        ),
        (
            n_apex[0],
            n_apex[1],
            13.0 * boost * sym_scale,
            palette.node_apex,
            27.0 * sym_scale,
            (*palette.node_apex, 0.26 * halo_scale),
        ),
    ]

    return {
        "basin_poly": basin_poly,
        "basin_lip_stroke": basin_lip_stroke,
        "liquid_poly": liquid_poly,
        "root_poly": root_poly,
        "upper_stem": upper_stem,
        "left_bough": left_bough,
        "right_bough": right_bough,
        "right_twig": right_twig,
        "rgrad": (gx0, gy0, gdx, gdy, ginv_len2),
        "nodes": nodes,
    }


def render_pensieve_rgba(
    size: int,
    *,
    platform_style: str = "mac",
    variant: IconVariant = "dark",
) -> bytes:
    """Render Pensieve Radix Tree icon at `size x size` in normalized 1024-unit space.

    platform_style:
      - "mac": 824x824 Apple HIG squircle centered in 1024x1024 with soft drop shadow.
      - "win": 944x944 full-presence squircle for crisp 16..256px Windows taskbar/Explorer icons.
    variant:
      - "dark":  Warm Obsidian + Ivory + Pure Jade + Amber (default).
      - "light": Warm Linen + Charcoal Ink + Pure Jade + Deep Amber.
    """
    if size <= 0:
        raise ValueError(f"size must be positive, got {size}")
    if platform_style not in ("mac", "win"):
        raise ValueError(f"platform_style must be 'mac' or 'win', got {platform_style!r}")
    palette = _resolve_palette(variant)

    inv_scale = 1024.0 / size
    aa = max(1.15 * inv_scale, 1.0)
    small_hint = size <= 48

    half_tile = 412.0 if platform_style == "mac" else 472.0
    corner_r = 185.0 if platform_style == "mac" else 208.0
    sym_scale = 3.60 if platform_style == "mac" else 3.96
    inner_half = half_tile - corner_r
    enable_shadow = platform_style == "mac" and size >= 64
    shadow_offset_y = 16.0
    shadow_blur = 28.0

    scene = _build_scaled_scene(512.0, sym_scale, palette, small_hint=small_hint)
    basin_poly: _PolyContour = scene["basin_poly"]  # type: ignore[assignment]
    basin_lip_stroke: _StrokeChain = scene["basin_lip_stroke"]  # type: ignore[assignment]
    liquid_poly: _PolyContour = scene["liquid_poly"]  # type: ignore[assignment]
    root_poly: _PolyContour = scene["root_poly"]  # type: ignore[assignment]
    upper_stem: _StrokeChain = scene["upper_stem"]  # type: ignore[assignment]
    left_bough: _StrokeChain = scene["left_bough"]  # type: ignore[assignment]
    right_bough: _StrokeChain = scene["right_bough"]  # type: ignore[assignment]
    right_twig: _StrokeChain = scene["right_twig"]  # type: ignore[assignment]
    gx0, gy0, gdx, gdy, ginv_len2 = scene["rgrad"]  # type: ignore[misc]
    nodes: list[tuple[float, float, float, RGB, float, tuple[float, float, float, float]]] = (
        scene["nodes"]  # type: ignore[assignment]
    )

    trunk_xmin = min(root_poly.xmin, upper_stem.xmin, left_bough.xmin)
    trunk_ymin = min(root_poly.ymin, upper_stem.ymin, left_bough.ymin)
    trunk_xmax = max(root_poly.xmax, upper_stem.xmax, left_bough.xmax)
    trunk_ymax = max(root_poly.ymax, upper_stem.ymax, left_bough.ymax)

    right_xmin = min(right_bough.xmin, right_twig.xmin)
    right_ymin = min(right_bough.ymin, right_twig.ymin)
    right_xmax = max(right_bough.xmax, right_twig.xmax)
    right_ymax = max(right_bough.ymax, right_twig.ymax)

    nodes_ymin = min(ncy - max(nr + aa + 2.0, hr) for _ncx, ncy, nr, _ncol, hr, _hcol in nodes)
    nodes_ymax = max(ncy + max(nr + aa + 2.0, hr) for _ncx, ncy, nr, _ncol, hr, _hcol in nodes)

    rim_scale = max(1.0, inv_scale * 0.5)
    rim_center = -1.8 * rim_scale
    rim_sigma = 1.6 * rim_scale
    rim_min_sdf = rim_center - 3.2 * rim_sigma

    tile_min = 512.0 - half_tile
    tile_span = half_tile * 2.0
    crown_cx = tile_min + 0.45 * tile_span
    crown_cy = tile_min + 0.22 * tile_span
    crown_r = 0.38 * tile_span

    coords = [(i + 0.5) * inv_scale for i in range(size)]
    tile_qx = [abs(c - 512.0) - inner_half for c in coords]
    sh_qy = [abs(c - (512.0 + shadow_offset_y)) - inner_half for c in coords]

    bg0, bg1, bg2 = palette.bg0, palette.bg1, palette.bg2
    crown_glow = palette.crown_glow
    crown_alpha = palette.crown_alpha
    basin_col = palette.basin
    basin_lip = palette.basin_lip
    basin_lip_alpha = palette.basin_lip_alpha
    liquid_col = palette.liquid
    trunk_col = palette.trunk
    teal_br = palette.teal_br
    rim_top, rim_bot = palette.rim_top, palette.rim_bot
    rim_top_a = palette.rim_top_alpha
    rim_bot_a = palette.rim_bot_alpha
    shadow_rgb = palette.shadow_rgb
    shadow_alpha = palette.shadow_alpha
    enable_halos = palette.enable_node_halos and size >= 48
    spec_boost = palette.spec_boost

    buf = bytearray(size * size * 4)
    idx = 0

    for iy in range(size):
        y = coords[iy]
        qy = tile_qx[iy]
        qy_pos = qy if qy > 0.0 else 0.0
        sqy = sh_qy[iy]
        sqy_pos = sqy if sqy > 0.0 else 0.0

        gy_t = _clamp01((y - tile_min) / tile_span)
        dy_crown = (y - crown_cy) / crown_r
        dy_crown2 = dy_crown * dy_crown

        in_basin_y = (basin_poly.ymin - aa) <= y <= (basin_poly.ymax + aa)
        in_liquid_y = (liquid_poly.ymin - aa) <= y <= (liquid_poly.ymax + aa)
        in_trunk_y = (trunk_ymin - aa) <= y <= (trunk_ymax + aa)
        in_right_y = (right_ymin - aa) <= y <= (right_ymax + aa)
        in_nodes_y = nodes_ymin <= y <= nodes_ymax

        for ix in range(size):
            x = coords[ix]
            qx = tile_qx[ix]
            qx_pos = qx if qx > 0.0 else 0.0
            outside = math.hypot(qx_pos, qy_pos)
            inside = min(qx if qx > qy else qy, 0.0)
            sdf_tile = outside + inside - corner_r

            out_r = 0.0
            out_g = 0.0
            out_b = 0.0
            out_a = 0.0

            if enable_shadow and sdf_tile > -aa * 2.0:
                sh_out = math.hypot(qx_pos, sqy_pos)
                sh_in = min(qx if qx > sqy else sqy, 0.0)
                sdf_sh = sh_out + sh_in - corner_r
                if sdf_sh < shadow_blur * 1.6:
                    sh_t = 1.0 - _smoothstep(-6.0, shadow_blur * 1.45, sdf_sh)
                    sh_a = shadow_alpha * (sh_t * sh_t)
                    if sh_a > 0.002:
                        out_r, out_g, out_b, out_a = shadow_rgb[0], shadow_rgb[1], shadow_rgb[2], sh_a

            tile_cov = 1.0 - _smoothstep(-aa, aa, sdf_tile)
            if tile_cov > 0.0:
                # 1. Base squircle surface gradient
                gx_t = _clamp01((x - tile_min) / tile_span)
                diag_t = _clamp01(0.38 * gx_t + 0.62 * gy_t)
                if diag_t <= 0.54:
                    seg_t = diag_t / 0.54
                    tr = _lerp(bg0[0], bg1[0], seg_t)
                    tg = _lerp(bg0[1], bg1[1], seg_t)
                    tb = _lerp(bg0[2], bg1[2], seg_t)
                else:
                    seg_t = (diag_t - 0.54) / 0.46
                    tr = _lerp(bg1[0], bg2[0], seg_t)
                    tg = _lerp(bg1[1], bg2[1], seg_t)
                    tb = _lerp(bg1[2], bg2[2], seg_t)

                # 2. Restrained top crown amber illumination (strictly confined to upper canopy)
                if dy_crown2 < 1.0:
                    dx_crown = (x - crown_cx) / crown_r
                    cd2 = dx_crown * dx_crown + dy_crown2
                    if cd2 < 1.0:
                        cw = ((1.0 - cd2) ** 2) * crown_alpha
                        tr, tg, tb, _ = _blend_over(
                            tr, tg, tb, 1.0, crown_glow[0], crown_glow[1], crown_glow[2], cw
                        )

                # 3. Upper canopy node ambient halos (dark theme only)
                if in_nodes_y and enable_halos:
                    for ncx, ncy, _nr, _ncol, hr, hcol in nodes:
                        if hcol[3] > 0.0 and abs(x - ncx) < hr and abs(y - ncy) < hr:
                            nd = math.hypot(x - ncx, y - ncy)
                            if nd < hr:
                                hw = (1.0 - nd / hr) ** 2.3
                                tr, tg, tb, _ = _blend_over(
                                    tr, tg, tb, 1.0, hcol[0], hcol[1], hcol[2], hcol[3] * hw
                                )

                # 4. Sculpted Pensieve shallow basin + subtle inner-lip sheen
                if in_basin_y and (basin_poly.xmin - aa) <= x <= (basin_poly.xmax + aa):
                    sdf_b = _sdf_closed_poly(x, y, basin_poly)
                    if sdf_b < aa:
                        bcov = 1.0 - _smoothstep(-aa, aa, sdf_b)
                        tr, tg, tb, _ = _blend_over(
                            tr, tg, tb, 1.0, basin_col[0], basin_col[1], basin_col[2], bcov
                        )
                        if not small_hint and size >= 64 and bcov > 0.01:
                            if (basin_lip_stroke.ymin - aa) <= y <= (basin_lip_stroke.ymax + aa):
                                sdf_lip = _sdf_stroke(x, y, basin_lip_stroke)
                                if sdf_lip < aa:
                                    lcov = (1.0 - _smoothstep(-aa, aa, sdf_lip)) * basin_lip_alpha * (bcov * bcov)
                                    tr, tg, tb, _ = _blend_over(
                                        tr, tg, tb, 1.0, basin_lip[0], basin_lip[1], basin_lip[2], lcov
                                    )

                # 5. Pure solid jade-green liquid meniscus (100% isolated negative space)
                if in_liquid_y and (liquid_poly.xmin - aa) <= x <= (liquid_poly.xmax + aa):
                    sdf_l = _sdf_closed_poly(x, y, liquid_poly)
                    if sdf_l < aa:
                        lcov2 = 1.0 - _smoothstep(-aa, aa, sdf_l)
                        tr, tg, tb, _ = _blend_over(
                            tr, tg, tb, 1.0, liquid_col[0], liquid_col[1], liquid_col[2], lcov2
                        )

                # 6. Right growth branch & upward secondary twig (CSG SDF union + smoothstep crotch gradient)
                if in_right_y and (right_xmin - aa) <= x <= (right_xmax + aa):
                    sdf_rb = 1e30
                    if (right_bough.xmin - aa) <= x <= (right_bough.xmax + aa) and (
                        right_bough.ymin - aa
                    ) <= y <= (right_bough.ymax + aa):
                        sdf_rb = _sdf_stroke(x, y, right_bough)
                    sdf_rt = 1e30
                    if (right_twig.xmin - aa) <= x <= (right_twig.xmax + aa) and (
                        right_twig.ymin - aa
                    ) <= y <= (right_twig.ymax + aa):
                        sdf_rt = _sdf_stroke(x, y, right_twig)
                    sdf_r_union = sdf_rb if sdf_rb < sdf_rt else sdf_rt
                    if sdf_r_union < aa:
                        rcov = 1.0 - _smoothstep(-aa, aa, sdf_r_union)
                        gt = ((x - gx0) * gdx + (y - gy0) * gdy) * ginv_len2
                        mix = 1.0 if sdf_rt < sdf_rb else _smoothstep(0.11, 0.36, gt)
                        rr = _lerp(trunk_col[0], teal_br[0], mix)
                        rg = _lerp(trunk_col[1], teal_br[1], mix)
                        rb = _lerp(trunk_col[2], teal_br[2], mix)
                        tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, rr, rg, rb, rcov)

                # 7. Monolithic CSG SDF union of tapered trunk root, upper stem & left bough
                if in_trunk_y and (trunk_xmin - aa) <= x <= (trunk_xmax + aa):
                    sdf_t = 1e30
                    if (root_poly.xmin - aa) <= x <= (root_poly.xmax + aa) and (
                        root_poly.ymin - aa
                    ) <= y <= (root_poly.ymax + aa):
                        sdf_t = _sdf_closed_poly(x, y, root_poly)
                    if (upper_stem.xmin - aa) <= x <= (upper_stem.xmax + aa) and (
                        upper_stem.ymin - aa
                    ) <= y <= (upper_stem.ymax + aa):
                        d_stem = _sdf_stroke(x, y, upper_stem)
                        if d_stem < sdf_t:
                            sdf_t = d_stem
                    if (left_bough.xmin - aa) <= x <= (left_bough.xmax + aa) and (
                        left_bough.ymin - aa
                    ) <= y <= (left_bough.ymax + aa):
                        d_lb = _sdf_stroke(x, y, left_bough)
                        if d_lb < sdf_t:
                            sdf_t = d_lb
                    if sdf_t < aa:
                        tcov = 1.0 - _smoothstep(-aa, aa, sdf_t)
                        tr, tg, tb, _ = _blend_over(
                            tr, tg, tb, 1.0, trunk_col[0], trunk_col[1], trunk_col[2], tcov
                        )

                # 8. Four crisp crystal terminal nodes
                if in_nodes_y:
                    for ncx, ncy, nr, ncol, _hr, _hcol in nodes:
                        bound = nr + aa + 2.0
                        if abs(x - ncx) <= bound and abs(y - ncy) <= bound:
                            nd = math.hypot(x - ncx, y - ncy)
                            if nd < nr + aa:
                                ncov = 1.0 - _smoothstep(nr - aa, nr + aa, nd)
                                spec = _clamp01(
                                    1.0
                                    - math.hypot(x - (ncx - nr * 0.28), y - (ncy - nr * 0.28)) / (nr * 1.18)
                                )
                                nr_c = min(255.0, ncol[0] + spec_boost * spec)
                                ng_c = min(255.0, ncol[1] + spec_boost * spec)
                                nb_c = min(255.0, ncol[2] + (spec_boost * 0.8) * spec)
                                tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, nr_c, ng_c, nb_c, ncov)

                # 9. Smooth Gaussian inner specular rim bevel (dynamic cutoff prevents step banding)
                if size >= 32 and rim_min_sdf <= sdf_tile <= aa:
                    rim_bell = math.exp(-(((sdf_tile - rim_center) / rim_sigma) ** 2))
                    rim_a = rim_bell * _lerp(rim_top_a, rim_bot_a, gy_t)
                    if rim_a > 0.004:
                        rim_r = _lerp(rim_top[0], rim_bot[0], gy_t)
                        rim_g = _lerp(rim_top[1], rim_bot[1], gy_t)
                        rim_b = _lerp(rim_top[2], rim_bot[2], gy_t)
                        tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, rim_r, rim_g, rim_b, rim_a)

                tr = min(255.0, max(0.0, tr))
                tg = min(255.0, max(0.0, tg))
                tb = min(255.0, max(0.0, tb))
                out_r, out_g, out_b, out_a = _blend_over(
                    out_r, out_g, out_b, out_a, tr, tg, tb, tile_cov
                )

            buf[idx] = int(min(255, max(0, round(out_r))))
            buf[idx + 1] = int(min(255, max(0, round(out_g))))
            buf[idx + 2] = int(min(255, max(0, round(out_b))))
            buf[idx + 3] = int(min(255, max(0, round(out_a * 255.0))))
            idx += 4

    return bytes(buf)


def downsample_2x_rgba(rgba: bytes, src_size: int) -> bytes:
    """Exact 2x2 premultiplied-alpha box downsample from src_size to src_size // 2."""
    dst_size = src_size // 2
    out = bytearray(dst_size * dst_size * 4)
    stride = src_size * 4
    oi = 0
    for y in range(dst_size):
        r0 = (2 * y) * stride
        r1 = r0 + stride
        for x in range(dst_size):
            c0 = (2 * x) * 4
            c1 = c0 + 4
            p00 = r0 + c0
            p01 = r0 + c1
            p10 = r1 + c0
            p11 = r1 + c1

            pr = 0.0
            pg = 0.0
            pb = 0.0
            pa = 0.0
            for p in (p00, p01, p10, p11):
                a = rgba[p + 3] / 255.0
                pr += rgba[p] * a
                pg += rgba[p + 1] * a
                pb += rgba[p + 2] * a
                pa += a
            pa *= 0.25
            if pa <= 1e-6:
                out[oi : oi + 4] = b"\x00\x00\x00\x00"
            else:
                inv_a = 0.25 / pa
                out[oi] = int(min(255, max(0, round(pr * inv_a))))
                out[oi + 1] = int(min(255, max(0, round(pg * inv_a))))
                out[oi + 2] = int(min(255, max(0, round(pb * inv_a))))
                out[oi + 3] = int(min(255, max(0, round(pa * 255.0))))
            oi += 4
    return bytes(out)


def encode_png(rgba: bytes, width: int, height: int) -> bytes:
    """Encode straight-alpha RGBA bytes into a standard 32-bit PNG."""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag)
        crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    stride = width * 4
    raw = bytearray((stride + 1) * height)
    pos = 0
    for y in range(height):
        raw[pos] = 0  # Filter type 0 (None)
        pos += 1
        start = y * stride
        raw[pos : pos + stride] = rgba[start : start + stride]
        pos += stride
    compressed = zlib.compress(bytes(raw), level=9)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", compressed) + chunk(b"IEND", b"")


def build_icns(png_by_size: dict[int, bytes]) -> bytes:
    """Pack PNG payloads into a modern Apple .icns container (16x16 through 512x512@2x)."""
    slots: list[tuple[bytes, int]] = [
        (b"icp4", 16),
        (b"ic11", 32),   # 16x16@2x
        (b"icp5", 32),
        (b"ic12", 64),   # 32x32@2x
        (b"ic07", 128),
        (b"ic13", 256),  # 128x128@2x
        (b"ic08", 256),
        (b"ic14", 512),  # 256x256@2x
        (b"ic09", 512),
        (b"ic10", 1024), # 512x512@2x
    ]
    body = bytearray()
    for ostype, dim in slots:
        png = png_by_size[dim]
        body.extend(ostype)
        body.extend(struct.pack(">I", 8 + len(png)))
        body.extend(png)
    return b"icns" + struct.pack(">I", 8 + len(body)) + bytes(body)


def build_ico(png_by_size: dict[int, bytes]) -> bytes:
    """Pack multi-resolution PNG frames (16, 24, 32, 48, 64, 128, 256) into a Windows .ico."""
    sizes = [16, 24, 32, 48, 64, 128, 256]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    directory = bytearray()
    payloads = bytearray()
    offset = 6 + 16 * len(sizes)
    for dim in sizes:
        png = png_by_size[dim]
        w_byte = 0 if dim >= 256 else dim
        h_byte = 0 if dim >= 256 else dim
        directory.extend(
            struct.pack(
                "<BBBBHHII",
                w_byte,
                h_byte,
                0,   # palette count
                0,   # reserved
                1,   # color planes
                32,  # bits per pixel
                len(png),
                offset,
            )
        )
        payloads.extend(png)
        offset += len(png)
    return header + bytes(directory) + bytes(payloads)


def build_vector_svg(
    canvas_size: int,
    *,
    variant: IconVariant = "dark",
    tile_inset: float = 0.0,
    tile_rx: float = 7.5,
    sym_scale: float | None = None,
    small_hint: bool = False,
    include_size_attrs: bool = False,
) -> str:
    """Generate crisp vector SVG from the canonical Pensieve Radix Tree geometry."""
    palette = _resolve_palette(variant)
    tile_w = canvas_size - 2.0 * tile_inset
    center = canvas_size / 2.0
    s = sym_scale if sym_scale is not None else (tile_w / _SRC_TILE_SIZE)
    boost = 1.15 if small_hint else 1.0

    def fx(u: float) -> str:
        val = center + (u - _SRC_CENTER) * s
        return f"{val:.2f}".rstrip("0").rstrip(".")

    def fy(v: float) -> str:
        val = center + (v - _SRC_CENTER) * s
        return f"{val:.2f}".rstrip("0").rstrip(".")

    def fl(w: float) -> str:
        val = w * s
        return f"{val:.2f}".rstrip("0").rstrip(".")

    if small_hint:
        basin_d = (
            f"M{fx(56)} {fy(181)}C{fx(75)} {fy(191)} {fx(101)} {fy(196)} {fx(128)} {fy(196)}"
            f"C{fx(155)} {fy(196)} {fx(181)} {fy(191)} {fx(200)} {fy(181)}"
            f"C{fx(204.8)} {fy(178.5)} {fx(208.5)} {fy(183.2)} {fx(205.2)} {fy(187.8)}"
            f"C{fx(188)} {fy(209.5)} {fx(160)} {fy(216)} {fx(128)} {fy(216)}"
            f"C{fx(96)} {fy(216)} {fx(68)} {fy(209.5)} {fx(50.8)} {fy(187.8)}"
            f"C{fx(47.5)} {fy(183.2)} {fx(51.2)} {fy(178.5)} {fx(56)} {fy(181)}Z"
        )
        liquid_d = (
            f"M{fx(82)} {fy(171)}C{fx(96)} {fy(175.2)} {fx(112)} {fy(176.8)} {fx(128)} {fy(176.8)}"
            f"C{fx(144)} {fy(176.8)} {fx(160)} {fy(175.2)} {fx(174)} {fy(171)}"
            f"C{fx(177.2)} {fy(170)} {fx(179)} {fy(173.4)} {fx(176)} {fy(175.4)}"
            f"C{fx(161)} {fy(181.8)} {fx(145)} {fy(184)} {fx(128)} {fy(184)}"
            f"C{fx(111)} {fy(184)} {fx(95)} {fy(181.8)} {fx(80)} {fy(175.4)}"
            f"C{fx(77)} {fy(173.4)} {fx(78.8)} {fy(170)} {fx(82)} {fy(171)}Z"
        )
        r_bot, r_cur, r_trn = 164.2, 163.0, 160.5
    else:
        basin_d = (
            f"M{fx(58)} {fy(177.5)}C{fx(76)} {fy(187.5)} {fx(101)} {fy(192)} {fx(128)} {fy(192)}"
            f"C{fx(155)} {fy(192)} {fx(180)} {fy(187.5)} {fx(198)} {fy(177.5)}"
            f"C{fx(202.5)} {fy(175)} {fx(206.4)} {fy(179.2)} {fx(203)} {fy(183.6)}"
            f"C{fx(186.5)} {fy(204.6)} {fx(159.5)} {fy(211)} {fx(128)} {fy(211)}"
            f"C{fx(96.5)} {fy(211)} {fx(69.5)} {fy(204.6)} {fx(53)} {fy(183.6)}"
            f"C{fx(49.6)} {fy(179.2)} {fx(53.5)} {fy(175)} {fx(58)} {fy(177.5)}Z"
        )
        liquid_d = (
            f"M{fx(82)} {fy(171.2)}C{fx(96)} {fy(175.8)} {fx(112)} {fy(177.4)} {fx(128)} {fy(177.4)}"
            f"C{fx(144)} {fy(177.4)} {fx(160)} {fy(175.8)} {fx(174)} {fy(171.2)}"
            f"C{fx(176.8)} {fy(170.3)} {fx(178.4)} {fy(173.2)} {fx(175.8)} {fy(174.9)}"
            f"C{fx(161)} {fy(181.2)} {fx(145)} {fy(183.4)} {fx(128)} {fy(183.4)}"
            f"C{fx(111)} {fy(183.4)} {fx(95)} {fy(181.2)} {fx(80.2)} {fy(174.9)}"
            f"C{fx(77.6)} {fy(173.2)} {fx(79.2)} {fy(170.3)} {fx(82)} {fy(171.2)}Z"
        )
        r_bot, r_cur, r_trn = 168.8, 167.6, 165.0

    hw_top = 5.2 * boost
    hw_bot = 7.0 * boost
    root_d = (
        f"M{fx(128 - hw_top)} {fy(128)}L{fx(128 - hw_bot)} {fy(r_trn)}"
        f"C{fx(128 - hw_bot - 0.2)} {fy(r_cur)} {fx(128 - hw_bot + 1.8)} {fy(r_bot)} {fx(128)} {fy(r_bot)}"
        f"C{fx(128 + hw_bot - 1.8)} {fy(r_bot)} {fx(128 + hw_bot + 0.2)} {fy(r_cur)} {fx(128 + hw_bot)} {fy(r_trn)}"
        f"L{fx(128 + hw_top)} {fy(128)}Z"
    )

    clip_def = (
        ""
        if small_hint
        else f'\n    <clipPath id="ps-bclip"><path d="{basin_d}"/></clipPath>'
    )
    lip_el = (
        ""
        if small_hint
        else (
            f'\n  <path d="M{fx(62)} {fy(179.8)}C{fx(80)} {fy(189.2)} {fx(103)} {fy(193.3)} {fx(128)} {fy(193.3)}'
            f'C{fx(153)} {fy(193.3)} {fx(176)} {fy(189.2)} {fx(194)} {fy(179.8)}" '
            f'clip-path="url(#ps-bclip)" fill="none" stroke="{palette.basin_lip_hex}" '
            f'stroke-opacity="{palette.basin_lip_alpha:.2f}" stroke-width="{fl(1.6)}" stroke-linecap="round"/>'
        )
    )

    size_attrs = f' width="{canvas_size}" height="{canvas_size}"' if include_size_attrs else ""
    t_xy = f"{tile_inset:.1f}".rstrip("0").rstrip(".")
    t_wh = f"{tile_w:.1f}".rstrip("0").rstrip(".")
    t_rx = f"{tile_rx:.1f}".rstrip("0").rstrip(".")
    tile_pos = "" if tile_inset == 0.0 else f' x="{t_xy}" y="{t_xy}"'

    rim_sw = max(0.75, round(2.0 * s, 2))
    r_in = round(tile_inset + rim_sw * 0.5, 2)
    r_wh = round(canvas_size - 2.0 * r_in, 2)
    r_rx = round(max(1.0, tile_rx - rim_sw * 0.5), 2)
    rim_el = (
        ""
        if canvas_size <= 32
        else (
            f'\n  <rect x="{r_in:.2f}" y="{r_in:.2f}" width="{r_wh:.2f}" height="{r_wh:.2f}" '
            f'rx="{r_rx:.2f}" fill="none" stroke="url(#ps-rim)" stroke-width="{rim_sw}"/>'
        )
    )

    rim_def = (
        ""
        if canvas_size <= 32
        else f"""
    <linearGradient id="ps-rim" x1="18%" y1="0%" x2="82%" y2="100%">
      <stop offset="0%" stop-color="{palette.rim_top_hex}" stop-opacity="{palette.rim_top_alpha:.2f}"/>
      <stop offset="100%" stop-color="{palette.rim_bot_hex}" stop-opacity="{palette.rim_bot_alpha:.2f}"/>
    </linearGradient>"""
    )

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_size} {canvas_size}"{size_attrs}>
  <defs>
    <linearGradient id="ps-bg" x1="14%" y1="8%" x2="86%" y2="94%">
      <stop offset="0%" stop-color="{palette.bg0_hex}"/>
      <stop offset="54%" stop-color="{palette.bg1_hex}"/>
      <stop offset="100%" stop-color="{palette.bg2_hex}"/>
    </linearGradient>
    <radialGradient id="ps-crown" cx="45%" cy="22%" r="38%">
      <stop offset="0%" stop-color="{palette.crown_hex}" stop-opacity="{palette.crown_alpha:.2f}"/>
      <stop offset="100%" stop-color="{palette.bg0_hex}" stop-opacity="0"/>
    </radialGradient>{rim_def}
    <linearGradient id="ps-rbr" x1="{fx(128)}" y1="{fy(133)}" x2="{fx(170)}" y2="{fy(70)}" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="{palette.trunk_hex}"/>
      <stop offset="11%" stop-color="{palette.trunk_hex}"/>
      <stop offset="36%" stop-color="{palette.teal_br_hex}"/>
      <stop offset="100%" stop-color="{palette.teal_br_hex}"/>
    </linearGradient>{clip_def}
  </defs>
  <rect{tile_pos} width="{t_wh}" height="{t_wh}" rx="{t_rx}" fill="url(#ps-bg)"/>
  <rect{tile_pos} width="{t_wh}" height="{t_wh}" rx="{t_rx}" fill="url(#ps-crown)"/>{rim_el}
  <path d="{basin_d}" fill="{palette.basin_hex}"/>{lip_el}
  <path d="{liquid_d}" fill="{palette.liquid_hex}"/>
  <path d="M{fx(149)} {fy(113.2)}C{fx(166)} {fy(114.5)} {fx(182)} {fy(110.5)} {fx(194)} {fy(99)}" fill="none" stroke="{palette.teal_br_hex}" stroke-width="{fl(6.8 * boost)}" stroke-linecap="round"/>
  <path d="M{fx(129.5)} {fy(132.5)}C{fx(138)} {fy(123)} {fx(149)} {fy(113.5)} {fx(160)} {fy(103.5)}Q{fx(169)} {fy(95)} {fx(169)} {fy(82)}L{fx(169)} {fy(67)}" fill="none" stroke="url(#ps-rbr)" stroke-width="{fl(8.8 * boost)}" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="M{fx(126.5)} {fy(145.5)}C{fx(118)} {fy(137.5)} {fx(105)} {fy(130.5)} {fx(84)} {fy(118)}Q{fx(69)} {fy(109)} {fx(69)} {fy(95)}L{fx(69)} {fy(86)}" fill="none" stroke="{palette.trunk_hex}" stroke-width="{fl(8.6 * boost)}" stroke-linecap="round" stroke-linejoin="round"/>
  <path d="{root_d}" fill="{palette.trunk_hex}"/>
  <path d="M{fx(128)} {fy(134)}L{fx(128)} {fy(118)}C{fx(128)} {fy(104)} {fx(114)} {fy(96)} {fx(114)} {fy(80)}L{fx(114)} {fy(55)}" fill="none" stroke="{palette.trunk_hex}" stroke-width="{fl(10.4 * boost)}" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="{fx(69)}" cy="{fy(86)}" r="{fl(10.0 * boost)}" fill="{palette.node_ivory_hex}"/>
  <circle cx="{fx(169)}" cy="{fy(67)}" r="{fl(10.6 * boost)}" fill="{palette.node_teal_hex}"/>
  <circle cx="{fx(194)}" cy="{fy(99)}" r="{fl(8.0 * boost)}" fill="{palette.node_teal_hex}"/>
  <circle cx="{fx(114)}" cy="{fy(55)}" r="{fl(13.0 * boost)}" fill="{palette.node_apex_hex}"/>
</svg>
"""


MASTER_ICON_SVG = build_vector_svg(
    1024,
    variant="dark",
    tile_inset=100.0,
    tile_rx=185.0,
    sym_scale=3.60,
    small_hint=False,
    include_size_attrs=True,
)

MASTER_ICON_LIGHT_SVG = build_vector_svg(
    1024,
    variant="light",
    tile_inset=100.0,
    tile_rx=185.0,
    sym_scale=3.60,
    small_hint=False,
    include_size_attrs=True,
)

FAVICON_SVG = build_vector_svg(
    32,
    variant="dark",
    tile_inset=0.0,
    tile_rx=7.5,
    small_hint=True,
    include_size_attrs=False,
)

FAVICON_LIGHT_SVG = build_vector_svg(
    32,
    variant="light",
    tile_inset=0.0,
    tile_rx=7.5,
    small_hint=True,
    include_size_attrs=False,
)

PLUGIN_LOGO_SVG = build_vector_svg(
    64,
    variant="dark",
    tile_inset=0.0,
    tile_rx=15.0,
    small_hint=False,
    include_size_attrs=False,
)


def _generate_variant_icons(
    variant: IconVariant,
    desktop_build: Path,
    frontend_public: Path,
) -> dict[str, Path]:
    suffix = "" if variant == "dark" else "-light"
    key_prefix = "" if variant == "dark" else "light_"

    # 1. macOS multi-resolution pyramid (1024 -> 512 -> 256 -> 128 -> 64; optical-hinted supersampled 32 & 16)
    mac_1024 = render_pensieve_rgba(1024, platform_style="mac", variant=variant)
    mac_512 = downsample_2x_rgba(mac_1024, 1024)
    mac_256 = downsample_2x_rgba(mac_512, 512)
    mac_128 = downsample_2x_rgba(mac_256, 256)
    mac_64 = downsample_2x_rgba(mac_128, 128)
    mac_32 = downsample_2x_rgba(render_pensieve_rgba(64, platform_style="mac", variant=variant), 64)
    mac_16 = downsample_2x_rgba(render_pensieve_rgba(32, platform_style="mac", variant=variant), 32)

    mac_pngs = {
        1024: encode_png(mac_1024, 1024, 1024),
        512: encode_png(mac_512, 512, 512),
        256: encode_png(mac_256, 256, 256),
        128: encode_png(mac_128, 128, 128),
        64: encode_png(mac_64, 64, 64),
        32: encode_png(mac_32, 32, 32),
        16: encode_png(mac_16, 16, 16),
    }

    # 2. Windows multi-resolution pyramid (full-presence tile + 2x supersampled small sizes)
    win_512 = render_pensieve_rgba(512, platform_style="win", variant=variant)
    win_256 = downsample_2x_rgba(win_512, 512)
    win_128 = downsample_2x_rgba(win_256, 256)
    win_64 = downsample_2x_rgba(win_128, 128)
    win_48 = downsample_2x_rgba(render_pensieve_rgba(96, platform_style="win", variant=variant), 96)
    win_32 = downsample_2x_rgba(render_pensieve_rgba(64, platform_style="win", variant=variant), 64)
    win_24 = downsample_2x_rgba(render_pensieve_rgba(48, platform_style="win", variant=variant), 48)
    win_16 = downsample_2x_rgba(render_pensieve_rgba(32, platform_style="win", variant=variant), 32)

    win_pngs = {
        256: encode_png(win_256, 256, 256),
        128: encode_png(win_128, 128, 128),
        64: encode_png(win_64, 64, 64),
        48: encode_png(win_48, 48, 48),
        32: encode_png(win_32, 32, 32),
        24: encode_png(win_24, 24, 24),
        16: encode_png(win_16, 16, 16),
    }

    paths = {
        f"{key_prefix}icon_svg": desktop_build / f"icon{suffix}.svg",
        f"{key_prefix}icon_png": desktop_build / f"icon{suffix}.png",
        f"{key_prefix}icon_icns": desktop_build / f"icon{suffix}.icns",
        f"{key_prefix}icon_ico": desktop_build / f"icon{suffix}.ico",
        f"{key_prefix}favicon_svg": frontend_public / f"favicon{suffix}.svg",
    }
    master_svg = MASTER_ICON_SVG if variant == "dark" else MASTER_ICON_LIGHT_SVG
    favicon_svg = FAVICON_SVG if variant == "dark" else FAVICON_LIGHT_SVG
    paths[f"{key_prefix}icon_svg"].write_text(master_svg, encoding="utf-8")
    paths[f"{key_prefix}icon_png"].write_bytes(mac_pngs[1024])
    paths[f"{key_prefix}icon_icns"].write_bytes(build_icns(mac_pngs))
    paths[f"{key_prefix}icon_ico"].write_bytes(build_ico(win_pngs))
    paths[f"{key_prefix}favicon_svg"].write_text(favicon_svg, encoding="utf-8")
    return paths


def generate_all_icons(desktop_build: Path = DESKTOP_BUILD, frontend_public: Path = FRONTEND_PUBLIC) -> dict[str, Path]:
    """Generate and write dark (default) and light desktop/web icon artifacts."""
    desktop_build.mkdir(parents=True, exist_ok=True)
    frontend_public.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for variant in ("dark", "light"):
        paths.update(_generate_variant_icons(variant, desktop_build, frontend_public))
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop-build", type=Path, default=DESKTOP_BUILD)
    parser.add_argument("--frontend-public", type=Path, default=FRONTEND_PUBLIC)
    args = parser.parse_args()
    paths = generate_all_icons(args.desktop_build, args.frontend_public)
    for key, path in paths.items():
        print(f"{key}: {path} ({path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
