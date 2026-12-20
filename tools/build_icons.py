"""Deterministically generate the unified Pensieve desktop and web icon suite.

Outputs (zero third-party Python dependencies; reproducible on macOS, Linux, and Windows):
- clients/desktop/build/icon.svg   (vector master)
- clients/desktop/build/icon.png   (1024x1024 Apple-HIG squircle master PNG with alpha shadow)
- clients/desktop/build/icon.icns  (multi-resolution macOS icon bundle: 16..1024 PNG chunks)
- clients/desktop/build/icon.ico   (multi-resolution Windows icon bundle: 16,24,32,48,64,128,256)
- frontend/public/favicon.svg      (crisp vector tab icon aligned with BrandMark)
"""

from __future__ import annotations

import argparse
import math
import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_BUILD = ROOT / "clients" / "desktop" / "build"
FRONTEND_PUBLIC = ROOT / "frontend" / "public"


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


def _sample_cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int,
) -> list[tuple[float, float, float]]:
    """Sample a cubic Bezier curve into (x, y, t) points."""
    pts: list[tuple[float, float, float]] = []
    for i in range(steps + 1):
        t = i / steps
        inv = 1.0 - t
        b0 = inv * inv * inv
        b1 = 3.0 * inv * inv * t
        b2 = 3.0 * inv * t * t
        b3 = t * t * t
        x = b0 * p0[0] + b1 * p1[0] + b2 * p2[0] + b3 * p3[0]
        y = b0 * p0[1] + b1 * p1[1] + b2 * p2[1] + b3 * p3[1]
        pts.append((x, y, t))
    return pts


def _precompute_segments(
    pts: list[tuple[float, float, float]],
) -> list[tuple[float, float, float, float, float, float, float]]:
    """Precompute line segments (ax, ay, dx, dy, inv_len2, t0, dt) for fast SDF."""
    segs: list[tuple[float, float, float, float, float, float, float]] = []
    for i in range(len(pts) - 1):
        ax, ay, t0 = pts[i]
        bx, by, t1 = pts[i + 1]
        dx = bx - ax
        dy = by - ay
        len2 = dx * dx + dy * dy
        inv_len2 = 1.0 / len2 if len2 > 1e-9 else 0.0
        segs.append((ax, ay, dx, dy, inv_len2, t0, t1 - t0))
    return segs


def _min_dist_to_segments(
    px: float,
    py: float,
    segs: list[tuple[float, float, float, float, float, float, float]],
) -> tuple[float, float]:
    """Return (min_distance, curve_t) from point (px, py) to polyline segments."""
    best_d2 = 1e30
    best_t = 0.0
    for ax, ay, dx, dy, inv_len2, t0, dt in segs:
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
            best_t = t0 + u * dt
    return math.sqrt(best_d2), best_t


def render_pensieve_rgba(size: int, *, platform_style: str = "mac") -> bytes:
    """Render Pensieve icon at `size x size` in normalized 1024-unit design space.

    platform_style:
      - "mac": 824x824 Apple HIG squircle centered in 1024x1024 with soft drop shadow.
      - "win": 944x944 full-presence squircle for crisp 16..256px Windows taskbar/Explorer icons.
    """
    scale = size / 1024.0
    inv_scale = 1024.0 / size
    # Pixel feather width in 1024-space (at least ~1.15 physical pixels)
    aa = max(1.15 * inv_scale, 1.0)
    # Small-icon legibility boost (<= 48px gets thicker strokes & larger nodes)
    small_boost = 1.24 if size <= 24 else (1.14 if size <= 48 else 1.0)

    half_tile = 412.0 if platform_style == "mac" else 472.0
    corner_r = 185.0 if platform_style == "mac" else 208.0
    inner_half = half_tile - corner_r
    enable_shadow = platform_style == "mac" and size >= 64
    shadow_offset_y = 16.0
    shadow_blur = 28.0

    # Precompute 1D coordinate mapping & exact rounded-rect SDF components
    coords = [(i + 0.5) * inv_scale for i in range(size)]
    tile_qx = [abs(c - 512.0) - inner_half for c in coords]
    sh_qy = [abs(c - (512.0 + shadow_offset_y)) - inner_half for c in coords]

    # Sculptural Pensieve geometry in 1024-space
    # 1. Outer Pensieve crescent basin
    basin_segs = _precompute_segments(
        _sample_cubic_bezier(
            (256.0, 646.0),
            (356.0, 776.0),
            (668.0, 776.0),
            (768.0, 646.0),
            40,
        )
    )
    # 2. Inner liquid memory ripple arc
    ripple_segs = _precompute_segments(
        _sample_cubic_bezier(
            (334.0, 636.0),
            (414.0, 704.0),
            (610.0, 704.0),
            (690.0, 636.0),
            28,
        )
    )
    # 3. Three rising thinking-graph branches from focal root (512, 586)
    root_pt = (512.0, 586.0)
    apex_pt = (512.0, 276.0)
    left_pt = (320.0, 384.0)
    right_pt = (704.0, 384.0)

    center_branch = _precompute_segments(
        _sample_cubic_bezier(root_pt, (512.0, 486.0), (512.0, 374.0), apex_pt, 16)
    )
    left_branch = _precompute_segments(
        _sample_cubic_bezier(root_pt, (486.0, 496.0), (346.0, 456.0), left_pt, 32)
    )
    right_branch = _precompute_segments(
        _sample_cubic_bezier(root_pt, (538.0, 496.0), (678.0, 456.0), right_pt, 32)
    )

    branch_half_w = 13.5 * small_boost
    center_half_w = 14.5 * small_boost

    # Nodes: (cx, cy, radius, (r, g, b), halo_radius, (hr, hg, hb, ha))
    nodes = [
        # Root focal node inside basin
        (root_pt[0], root_pt[1], 39.0 * small_boost, (250.0, 249.0, 255.0), 82.0, (168.0, 158.0, 245.0, 0.34)),
        # Apex core issue node
        (apex_pt[0], apex_pt[1], 45.0 * small_boost, (255.0, 255.0, 255.0), 94.0, (196.0, 186.0, 252.0, 0.36)),
        # Left lavender branch node
        (left_pt[0], left_pt[1], 35.5 * small_boost, (218.0, 212.0, 255.0), 74.0, (168.0, 158.0, 245.0, 0.30)),
        # Right aurora-teal branch node
        (right_pt[0], right_pt[1], 35.5 * small_boost, (114.0, 246.0, 228.0), 78.0, (52.0, 211.0, 191.0, 0.34)),
    ]

    buf = bytearray(size * size * 4)
    idx = 0

    for iy in range(size):
        y = coords[iy]
        qy = tile_qx[iy]
        qy_pos = qy if qy > 0.0 else 0.0
        sqy = sh_qy[iy]
        sqy_pos = sqy if sqy > 0.0 else 0.0

        # Precompute y-dependent background terms
        gy_t = _clamp01((y - 100.0) / 824.0)
        dy_aurora = (y - 648.0) / 340.0
        dy_aurora2 = dy_aurora * dy_aurora
        dy_top_glow = (y - 210.0) / 420.0
        dy_top_glow2 = dy_top_glow * dy_top_glow

        in_symbol_y = 180.0 <= y <= 820.0
        in_basin_y = 605.0 <= y <= 795.0
        in_ripple_y = 608.0 <= y <= 720.0
        in_branches_y = 240.0 <= y <= 618.0

        for ix in range(size):
            x = coords[ix]
            qx = tile_qx[ix]
            qx_pos = qx if qx > 0.0 else 0.0
            outside = math.hypot(qx_pos, qy_pos)
            inside = min(qx if qx > qy else qy, 0.0)
            # Exact Euclidean signed distance to rounded-rectangle edge (<0 inside, >0 outside)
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
                    sh_a = 0.25 * (sh_t * sh_t)
                    if sh_a > 0.002:
                        out_r, out_g, out_b, out_a = 14.0, 12.0, 30.0, sh_a

            tile_cov = 1.0 - _smoothstep(-aa, aa, sdf_tile)
            if tile_cov > 0.0:
                # 1. Deep twilight-indigo obsidian base gradient
                gx_t = _clamp01((x - 100.0) / 824.0)
                diag_t = _clamp01(0.38 * gx_t + 0.62 * gy_t)
                tr = _lerp(52.0, 20.0, diag_t)
                tg = _lerp(44.0, 18.0, diag_t)
                tb = _lerp(108.0, 43.0, diag_t)

                # 2. Top-left indigo crown illumination
                dx_top = (x - 360.0) / 460.0
                top_d2 = dx_top * dx_top + dy_top_glow2
                if top_d2 < 1.0:
                    w = (1.0 - top_d2) ** 2
                    tr += 34.0 * w
                    tg += 28.0 * w
                    tb += 68.0 * w

                # 3. Basin rising aurora luminescence (indigo + teal)
                dx_au = (x - 512.0) / 360.0
                au_d2 = dx_au * dx_au + dy_aurora2
                if au_d2 < 1.0:
                    w = (1.0 - au_d2) ** 2
                    teal_bias = _clamp01((x - 360.0) / 340.0)
                    tr += _lerp(42.0, 18.0, teal_bias) * w
                    tg += _lerp(36.0, 96.0, teal_bias) * w
                    tb += _lerp(92.0, 104.0, teal_bias) * w

                # 4. Foreground Pensieve emblem
                if in_symbol_y and 180.0 <= x <= 844.0:
                    # 4a. Ambient node halos (rendered beneath strokes for rich bloom)
                    for ncx, ncy, _nr, _ncol, hr, hcol in nodes:
                        if abs(x - ncx) < hr and abs(y - ncy) < hr:
                            nd = math.hypot(x - ncx, y - ncy)
                            if nd < hr:
                                hw = (1.0 - nd / hr) ** 2.2
                                tr, tg, tb, _ = _blend_over(
                                    tr, tg, tb, 1.0, hcol[0], hcol[1], hcol[2], hcol[3] * hw
                                )

                    # 4b. Inner liquid ripple arc
                    if in_ripple_y and 308.0 <= x <= 716.0 and size >= 24:
                        rd, rt = _min_dist_to_segments(x, y, ripple_segs)
                        # Tapered half-width: thicker in center, slender at tips
                        r_taper = math.sin(math.pi * _clamp01(rt))
                        r_hw = (3.5 + 5.8 * r_taper) * small_boost
                        if rd < r_hw + aa:
                            rcov = (1.0 - _smoothstep(r_hw - aa, r_hw + aa, rd)) * (0.35 + 0.45 * r_taper)
                            rr = _lerp(186.0, 104.0, rt)
                            rg = _lerp(176.0, 238.0, rt)
                            rb = _lerp(250.0, 224.0, rt)
                            tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, rr, rg, rb, rcov)

                    # 4c. Outer sculptural Pensieve crescent basin
                    if in_basin_y and 220.0 <= x <= 804.0:
                        bd, bt = _min_dist_to_segments(x, y, basin_segs)
                        b_taper = 0.36 + 0.64 * math.sin(math.pi * _clamp01(bt))
                        b_hw = (18.5 * small_boost) * b_taper
                        if bd < b_hw + aa:
                            bcov = 1.0 - _smoothstep(b_hw - aa, b_hw + aa, bd)
                            br = _lerp(228.0, 198.0, abs(bt - 0.5) * 1.4)
                            bg = _lerp(225.0, 238.0, bt)
                            bb = _lerp(255.0, 246.0, bt)
                            tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, br, bg, bb, bcov * 0.96)

                    # 4d. Three rising Thinking Graph branches
                    if in_branches_y:
                        # Left branch (pearl -> soft lavender)
                        if 286.0 <= x <= 538.0 and 366.0 <= y <= 612.0:
                            ld, lt = _min_dist_to_segments(x, y, left_branch)
                            if ld < branch_half_w + aa:
                                lcov = 1.0 - _smoothstep(branch_half_w - aa, branch_half_w + aa, ld)
                                lr = _lerp(244.0, 206.0, lt)
                                lg = _lerp(242.0, 198.0, lt)
                                lb = 255.0
                                tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, lr, lg, lb, lcov * 0.95)

                        # Right branch (pearl -> aurora teal)
                        if 486.0 <= x <= 738.0 and 366.0 <= y <= 612.0:
                            rd2, rt2 = _min_dist_to_segments(x, y, right_branch)
                            if rd2 < branch_half_w + aa:
                                rcov2 = 1.0 - _smoothstep(branch_half_w - aa, branch_half_w + aa, rd2)
                                rr2 = _lerp(244.0, 110.0, rt2)
                                rg2 = _lerp(244.0, 242.0, rt2)
                                rb2 = _lerp(255.0, 224.0, rt2)
                                tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, rr2, rg2, rb2, rcov2 * 0.95)

                        # Center primary stem (pearl white)
                        if abs(x - 512.0) <= center_half_w + aa + 4.0 and 254.0 <= y <= 608.0:
                            cd, _ct = _min_dist_to_segments(x, y, center_branch)
                            if cd < center_half_w + aa:
                                ccov = 1.0 - _smoothstep(center_half_w - aa, center_half_w + aa, cd)
                                tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, 250.0, 249.0, 255.0, ccov * 0.98)

                    # 4e. Crisp crystal nodes with subtle inner core depth
                    for ncx, ncy, nr, ncol, _hr, _hcol in nodes:
                        bound = nr + aa + 2.0
                        if abs(x - ncx) <= bound and abs(y - ncy) <= bound:
                            nd = math.hypot(x - ncx, y - ncy)
                            if nd < nr + aa:
                                ncov = 1.0 - _smoothstep(nr - aa, nr + aa, nd)
                                # Slight top-left specular gleam on each crystal node
                                spec = _clamp01(1.0 - math.hypot(x - (ncx - nr * 0.26), y - (ncy - nr * 0.26)) / (nr * 1.15))
                                nr_c = min(255.0, ncol[0] + 18.0 * spec)
                                ng_c = min(255.0, ncol[1] + 18.0 * spec)
                                nb_c = min(255.0, ncol[2] + 14.0 * spec)
                                tr, tg, tb, _ = _blend_over(tr, tg, tb, 1.0, nr_c, ng_c, nb_c, ncov)

                # 5. Smooth Gaussian inner specular rim bevel (zero hard cutoff banding)
                if size >= 32 and -12.0 <= sdf_tile <= aa:
                    rim_center = -1.8 * max(1.0, inv_scale * 0.5)
                    rim_sigma = 1.6 * max(1.0, inv_scale * 0.5)
                    rim_bell = math.exp(-(((sdf_tile - rim_center) / rim_sigma) ** 2))
                    top_light = _lerp(0.32, 0.09, gy_t)
                    rim_a = rim_bell * top_light
                    if rim_a > 0.004:
                        rim_r = _lerp(238.0, 110.0, gy_t)
                        rim_g = _lerp(234.0, 238.0, gy_t)
                        rim_b = 255.0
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

    _ = scale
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
    # Standard macOS PNG-based ICNS OSType tags (including Retina @2x slots)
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


MASTER_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024" width="1024" height="1024">
  <defs>
    <linearGradient id="ps-bg" x1="14%" y1="10%" x2="86%" y2="92%">
      <stop offset="0%" stop-color="#362D6E"/>
      <stop offset="52%" stop-color="#221D48"/>
      <stop offset="100%" stop-color="#14122B"/>
    </linearGradient>
    <radialGradient id="ps-aurora" cx="50%" cy="64%" r="38%">
      <stop offset="0%" stop-color="#34D3BF" stop-opacity="0.28"/>
      <stop offset="55%" stop-color="#8B7CF5" stop-opacity="0.18"/>
      <stop offset="100%" stop-color="#14122B" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="ps-rim" x1="20%" y1="0%" x2="80%" y2="100%">
      <stop offset="0%" stop-color="#EDE9FE" stop-opacity="0.34"/>
      <stop offset="100%" stop-color="#5EEAD4" stop-opacity="0.10"/>
    </linearGradient>
    <linearGradient id="ps-basin" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#DDD6FE"/>
      <stop offset="50%" stop-color="#F5F3FF"/>
      <stop offset="100%" stop-color="#99F6E4"/>
    </linearGradient>
    <linearGradient id="ps-branch-r" x1="0%" y1="100%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#F5F3FF"/>
      <stop offset="100%" stop-color="#6EE7D8"/>
    </linearGradient>
    <linearGradient id="ps-branch-l" x1="100%" y1="100%" x2="0%" y2="0%">
      <stop offset="0%" stop-color="#F5F3FF"/>
      <stop offset="100%" stop-color="#D6D0FF"/>
    </linearGradient>
  </defs>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#ps-bg)"/>
  <rect x="100" y="100" width="824" height="824" rx="185" fill="url(#ps-aurora)"/>
  <rect x="101.5" y="101.5" width="821" height="821" rx="183.5" fill="none" stroke="url(#ps-rim)" stroke-width="3"/>
  <path d="M334 636 C414 704 610 704 690 636" fill="none" stroke="#7CEEE0" stroke-opacity="0.62" stroke-width="14" stroke-linecap="round"/>
  <path d="M256 646 C356 776 668 776 768 646" fill="none" stroke="url(#ps-basin)" stroke-width="34" stroke-linecap="round"/>
  <path d="M512 586 C486 496 346 456 320 384" fill="none" stroke="url(#ps-branch-l)" stroke-width="27" stroke-linecap="round"/>
  <path d="M512 586 C538 496 678 456 704 384" fill="none" stroke="url(#ps-branch-r)" stroke-width="27" stroke-linecap="round"/>
  <path d="M512 586 L512 276" fill="none" stroke="#FAF9FF" stroke-width="29" stroke-linecap="round"/>
  <circle cx="512" cy="586" r="39" fill="#FAF9FF"/>
  <circle cx="512" cy="276" r="45" fill="#FFFFFF"/>
  <circle cx="320" cy="384" r="35.5" fill="#DAD4FF"/>
  <circle cx="704" cy="384" r="35.5" fill="#72F6E4"/>
</svg>
"""

FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
  <defs>
    <linearGradient id="bg" x1="12%" y1="8%" x2="88%" y2="94%">
      <stop offset="0%" stop-color="#3B3178"/>
      <stop offset="55%" stop-color="#231E4B"/>
      <stop offset="100%" stop-color="#15132D"/>
    </linearGradient>
    <linearGradient id="br" x1="0%" y1="100%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#F5F3FF"/>
      <stop offset="100%" stop-color="#67F3E0"/>
    </linearGradient>
  </defs>
  <rect width="32" height="32" rx="7.5" fill="url(#bg)"/>
  <path d="M7.2 20.6C10.5 24.8 21.5 24.8 24.8 20.6" fill="none" stroke="#E6E1FF" stroke-width="2.1" stroke-linecap="round"/>
  <path d="M10.4 19.3C13.2 21.6 18.8 21.6 21.6 19.3" fill="none" stroke="#72F6E4" stroke-width="1.35" stroke-linecap="round" opacity="0.78"/>
  <path d="M16 18.2C15.7 15.2 11.7 14.3 9.4 12" fill="none" stroke="#DCD6FF" stroke-width="1.85" stroke-linecap="round"/>
  <path d="M16 18.2C16.3 15.2 20.3 14.3 22.6 12" fill="none" stroke="url(#br)" stroke-width="1.85" stroke-linecap="round"/>
  <path d="M16 18.2V8.2" fill="none" stroke="#FFFFFF" stroke-width="2" stroke-linecap="round"/>
  <circle cx="16" cy="18.2" r="2.1" fill="#FFFFFF"/>
  <circle cx="16" cy="8.2" r="2.35" fill="#FFFFFF"/>
  <circle cx="9.4" cy="12" r="1.95" fill="#DAD4FF"/>
  <circle cx="22.6" cy="12" r="1.95" fill="#72F6E4"/>
</svg>
"""


def generate_all_icons(desktop_build: Path = DESKTOP_BUILD, frontend_public: Path = FRONTEND_PUBLIC) -> dict[str, Path]:
    """Generate and write all desktop and web icon artifacts."""
    desktop_build.mkdir(parents=True, exist_ok=True)
    frontend_public.mkdir(parents=True, exist_ok=True)

    # 1. macOS multi-resolution pyramid (1024 -> 512 -> 256 -> 128 -> 64; hand-hinted direct supersampled 32 & 16)
    mac_1024 = render_pensieve_rgba(1024, platform_style="mac")
    mac_512 = downsample_2x_rgba(mac_1024, 1024)
    mac_256 = downsample_2x_rgba(mac_512, 512)
    mac_128 = downsample_2x_rgba(mac_256, 256)
    mac_64 = downsample_2x_rgba(mac_128, 128)
    mac_32 = downsample_2x_rgba(render_pensieve_rgba(64, platform_style="mac"), 64)
    mac_16 = downsample_2x_rgba(render_pensieve_rgba(32, platform_style="mac"), 32)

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
    win_512 = render_pensieve_rgba(512, platform_style="win")
    win_256 = downsample_2x_rgba(win_512, 512)
    win_128 = downsample_2x_rgba(win_256, 256)
    win_64 = downsample_2x_rgba(win_128, 128)
    win_48 = downsample_2x_rgba(render_pensieve_rgba(96, platform_style="win"), 96)
    win_32 = downsample_2x_rgba(render_pensieve_rgba(64, platform_style="win"), 64)
    win_24 = downsample_2x_rgba(render_pensieve_rgba(48, platform_style="win"), 48)
    win_16 = downsample_2x_rgba(render_pensieve_rgba(32, platform_style="win"), 32)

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
        "icon_svg": desktop_build / "icon.svg",
        "icon_png": desktop_build / "icon.png",
        "icon_icns": desktop_build / "icon.icns",
        "icon_ico": desktop_build / "icon.ico",
        "favicon_svg": frontend_public / "favicon.svg",
    }
    paths["icon_svg"].write_text(MASTER_ICON_SVG, encoding="utf-8")
    paths["icon_png"].write_bytes(mac_pngs[1024])
    paths["icon_icns"].write_bytes(build_icns(mac_pngs))
    paths["icon_ico"].write_bytes(build_ico(win_pngs))
    paths["favicon_svg"].write_text(FAVICON_SVG, encoding="utf-8")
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
