"""Zero-dependency pure-Python RGBA renderers matching the Google Stitch Obsidian Telemetry mockup."""

from __future__ import annotations

import math


def _blend_pixel(buf: bytearray, idx: int, r: int, g: int, b: int, a: float) -> None:
    if a <= 0.0:
        return
    if a >= 1.0:
        buf[idx] = r
        buf[idx + 1] = g
        buf[idx + 2] = b
        buf[idx + 3] = 255
        return
    inv = 1.0 - a
    buf[idx] = int(buf[idx] * inv + r * a)
    buf[idx + 1] = int(buf[idx + 1] * inv + g * a)
    buf[idx + 2] = int(buf[idx + 2] * inv + b * a)
    buf[idx + 3] = min(255, int(buf[idx + 3] + (255 - buf[idx + 3]) * a))


def _lerp_rgb(c0: tuple[int, int, int], c1: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(c0[0] + (c1[0] - c0[0]) * t),
        int(c0[1] + (c1[1] - c0[1]) * t),
        int(c0[2] + (c1[2] - c0[2]) * t),
    )


def _vram_gradient_color(t: float) -> tuple[int, int, int]:
    """Exact Stitch gradient: #10b981 (0%) -> #34d399 (45%) -> #f59e0b (78%) -> #ef4444 (100%)."""
    if t <= 0.45:
        return _lerp_rgb((16, 185, 129), (52, 211, 153), t / 0.45)
    if t <= 0.78:
        return _lerp_rgb((52, 211, 153), (245, 158, 11), (t - 0.45) / 0.33)
    return _lerp_rgb((245, 158, 11), (239, 68, 68), (t - 0.78) / 0.22)


def _rounded_rect_coverage(x: float, y: float, x0: float, y0: float, x1: float, y1: float, radius: float) -> float:
    r = min(radius, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
    cx = max(x0 + r, min(x, x1 - r))
    cy = max(y0 + r, min(y, y1 - r))
    dx = x - cx
    dy = y - cy
    dist = math.hypot(dx, dy) - r
    if dist <= -0.5:
        return 1.0
    if dist >= 0.5:
        return 0.0
    return 0.5 - dist


def render_vram_bar_rgba(
    width: int,
    height: int,
    pct: float,
    limit_pct: float = 92.0,
    bg_rgb: tuple[int, int, int] = (9, 13, 22),
) -> bytes:
    """Render Stitch 1:1 rounded VRAM gradient gauge with overhanging 92% rose safety tick."""
    w = max(40, int(width))
    h = max(10, int(height))
    buf = bytearray(w * h * 4)

    # Fill background with opaque card color (#090d16)
    bg_r, bg_g, bg_b = bg_rgb
    for i in range(0, len(buf), 4):
        buf[i] = bg_r
        buf[i + 1] = bg_g
        buf[i + 2] = bg_b
        buf[i + 3] = 255

    # Track sits vertically centered with 2px vertical margin for the overhanging 92% tick
    pad_y = 2.0
    ty0, ty1 = pad_y, float(h) - pad_y
    track_h = max(4.0, ty1 - ty0)
    radius = track_h * 0.5
    clamped = max(0.0, min(100.0, pct))
    fill_x1 = (clamped / 100.0) * float(w)
    fill_span = max(fill_x1, 1.0)

    for y in range(h):
        fy = y + 0.5
        row_off = y * w * 4
        for x in range(w):
            fx = x + 0.5
            idx = row_off + x * 4
            track_cov = _rounded_rect_coverage(fx, fy, 0.5, ty0, float(w) - 0.5, ty1, radius)
            if track_cov > 0.0:
                # Subtle hairline track rim + recessed #0d1524 interior
                inner_cov = _rounded_rect_coverage(fx, fy, 1.5, ty0 + 1.0, float(w) - 1.5, ty1 - 1.0, max(1.0, radius - 1.0))
                _blend_pixel(buf, idx, 32, 41, 59, track_cov * 0.72)
                if inner_cov > 0.0:
                    _blend_pixel(buf, idx, 14, 21, 36, inner_cov)
                # Gradient fill clipped cleanly inside track
                if clamped > 0.2 and fx <= fill_x1 + 0.5:
                    fill_cov = _rounded_rect_coverage(fx, fy, 1.0, ty0 + 0.5, max(1.0 + track_h, fill_x1), ty1 - 0.5, max(1.5, radius - 0.5))
                    # Clip strictly at fill_x1 for very small percentages
                    if fill_x1 < track_h:
                        fill_cov = min(fill_cov, max(0.0, min(1.0, fill_x1 - fx + 0.5)))
                    cov = min(track_cov, fill_cov)
                    if cov > 0.0:
                        # Stitch gradient spans across the active fill width (or full bar as it grows)
                        grad_t = min(1.0, (fx / fill_span) * max(0.72, clamped / 100.0))
                        gr, gg, gb = _vram_gradient_color(grad_t)
                        _blend_pixel(buf, idx, gr, gg, gb, cov)

    # Exact 92% crimson/rose vertical safety limit tick mark overhanging track
    tick_x = int(round((max(10.0, min(98.0, limit_pct)) / 100.0) * (w - 1)))
    for y in range(h):
        for dx in (0, 1):
            tx = tick_x + dx
            if 0 <= tx < w:
                alpha = 0.90 if dx == 0 else 0.55
                _blend_pixel(buf, (y * w + tx) * 4, 251, 113, 133, alpha)

    return bytes(buf)


def render_sparkline_rgba(
    width: int,
    height: int,
    points: list[float],
    alert_level: str = "ok",
) -> bytes:
    """Render Stitch 1:1 oscilloscope cyan sparkline with vertical gradient fill & live tip dot."""
    w = max(60, int(width))
    h = max(18, int(height))
    buf = bytearray(w * h * 4)

    # Recessed dark well (#05080f) with 1px subtle border
    for y in range(h):
        row_off = y * w * 4
        is_border_y = y == 0 or y == h - 1
        for x in range(w):
            idx = row_off + x * 4
            if is_border_y or x == 0 or x == w - 1:
                buf[idx] = 26
                buf[idx + 1] = 35
                buf[idx + 2] = 52
                buf[idx + 3] = 255
            else:
                buf[idx] = 5
                buf[idx + 1] = 8
                buf[idx + 2] = 15
                buf[idx + 3] = 255

    if alert_level == "crit":
        line_rgb = (248, 113, 113)
        fill_rgb = (239, 68, 68)
        dot_rgb = (254, 202, 202)
    elif alert_level == "warn":
        line_rgb = (251, 191, 36)
        fill_rgb = (245, 158, 11)
        dot_rgb = (254, 243, 199)
    else:
        line_rgb = (34, 211, 238)  # #22d3ee
        fill_rgb = (0, 229, 255)   # #00e5ff
        dot_rgb = (0, 229, 255)

    pts = list(points) if points else [0.0, 0.0]
    if len(pts) == 1:
        pts = [pts[0], pts[0]]

    # Subtle adaptive vertical zoom when idle/flat so tiny ripples still read cleanly,
    # while preserving real scale against 0..100%
    p_min = min(pts)
    p_max = max(pts)
    top_pad = 4.0
    bot_pad = 3.0
    usable_h = max(4.0, float(h) - top_pad - bot_pad)

    # Map each horizontal pixel x in [4, w-6] to interpolated y coordinate
    x_start = 4
    x_end = w - 6
    span_x = max(1, x_end - x_start)
    n_seg = len(pts) - 1

    ys: list[float] = []
    for x in range(x_start, x_end + 1):
        t = (x - x_start) / float(span_x)
        pos = t * n_seg
        i0 = min(n_seg, int(pos))
        i1 = min(n_seg, i0 + 1)
        frac = pos - i0
        val = pts[i0] * (1.0 - frac) + pts[i1] * frac
        # Blend 0..100 scale with slight visual floor so 50% sits near mid-well like Stitch
        norm = max(0.0, min(1.0, val / 100.0))
        if p_max - p_min < 2.0 and p_max < 12.0:
            norm = max(0.08, norm)
        y_coord = top_pad + (1.0 - norm) * usable_h
        ys.append(y_coord)

    # Draw vertical gradient fill under the curve + antialiased 1.5px stroke
    fr, fg, fb = fill_rgb
    lr, lg, lb = line_rgb
    for i, y_val in enumerate(ys):
        x = x_start + i
        y_top = max(1, int(math.floor(y_val)))
        for y in range(y_top, h - 1):
            depth = (y - y_val) / max(1.0, (h - 1) - y_val)
            alpha = 0.28 * max(0.0, 1.0 - depth)
            if alpha > 0.01:
                _blend_pixel(buf, (y * w + x) * 4, fr, fg, fb, alpha)

        # Antialiased stroke around y_val (accounting for local slope for smooth diagonals)
        slope = 0.0
        if 0 < i < len(ys) - 1:
            slope = abs(ys[i + 1] - ys[i - 1]) * 0.5
        half_thick = 0.85 + min(1.2, slope * 0.35)
        y_lo = max(1, int(math.floor(y_val - half_thick - 1.0)))
        y_hi = min(h - 2, int(math.ceil(y_val + half_thick + 1.0)))
        for y in range(y_lo, y_hi + 1):
            dist = abs((y + 0.5) - y_val)
            if dist <= half_thick:
                cov = 1.0
            elif dist < half_thick + 1.0:
                cov = 1.0 - (dist - half_thick)
            else:
                cov = 0.0
            if cov > 0.0:
                _blend_pixel(buf, (y * w + x) * 4, lr, lg, lb, cov)

    # Live glowing tip dot at right end (x_end, ys[-1])
    tip_x = float(x_end)
    tip_y = ys[-1]
    dr, dg, db = dot_rgb
    for y in range(max(1, int(tip_y) - 4), min(h - 1, int(tip_y) + 5)):
        for x in range(max(1, int(tip_x) - 4), min(w - 1, int(tip_x) + 5)):
            d = math.hypot((x + 0.5) - tip_x, (y + 0.5) - tip_y)
            if d <= 2.0:
                _blend_pixel(buf, (y * w + x) * 4, dr, dg, db, 1.0)
            elif d <= 4.0:
                _blend_pixel(buf, (y * w + x) * 4, dr, dg, db, 0.35 * (1.0 - (d - 2.0) / 2.0))

    return bytes(buf)
