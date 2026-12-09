"""Zero-dependency pure-Python RGBA renderers for the VRAM bar and sparkline (Dark & Light)."""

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


def _rounded_rect_coverage(x: float, y: float, x0: float, y0: float, x1: float, y1: float, radius: float) -> float:
    r = min(radius, (x1 - x0) * 0.5, (y1 - y0) * 0.5)
    cx = max(x0 + r, min(x, x1 - r))
    cy = max(y0 + r, min(y, y1 - r))
    dist = math.hypot(x - cx, y - cy) - r
    if dist <= -0.5:
        return 1.0
    if dist >= 0.5:
        return 0.0
    return 0.5 - dist


def render_vram_bar_rgba(
    width: int,
    height: int,
    pct: float,
    llm_pct: float = 0.0,
    theme: str = "dark",
) -> bytes:
    """Render 2-segment stacked VRAM bar: Light Blue = Ollama/LLM, Red = Other Apps (no limit tick)."""
    w = max(40, int(width))
    h = max(8, int(height))
    buf = bytearray(w * h * 4)

    is_light = theme == "light"
    bg_rgb = (255, 255, 255) if is_light else (20, 23, 28)        # #FFFFFF / #14171C
    track_rgb = (241, 245, 249) if is_light else (27, 31, 38)     # #F1F5F9 / #1B1F26
    rim_rgb = (226, 232, 240) if is_light else (38, 43, 52)       # #E2E8F0 / subtle rim
    llm_rgb = (56, 189, 248) if is_light else (88, 166, 255)      # Light blue (#38BDF8 / #58A6FF)
    other_rgb = (239, 68, 68) if is_light else (248, 81, 73)      # Red (#EF4444 / #F85149)

    bg_r, bg_g, bg_b = bg_rgb
    for i in range(0, len(buf), 4):
        buf[i] = bg_r
        buf[i + 1] = bg_g
        buf[i + 2] = bg_b
        buf[i + 3] = 255

    pad_y = 1.0
    ty0, ty1 = pad_y, float(h) - pad_y
    track_h = max(5.0, ty1 - ty0)
    radius = track_h * 0.5

    total_clamped = max(0.0, min(100.0, pct))
    llm_clamped = max(0.0, min(total_clamped, llm_pct))
    llm_x1 = (llm_clamped / 100.0) * float(w)
    total_x1 = (total_clamped / 100.0) * float(w)
    has_both = llm_clamped > 0.3 and (total_clamped - llm_clamped) > 0.3
    sep_gap = 1.5 if has_both else 0.0

    tr, tg, tb = track_rgb
    rr, rg, rb = rim_rgb
    lr, lg, lb = llm_rgb
    or_, og, ob = other_rgb

    for y in range(h):
        fy = y + 0.5
        row_off = y * w * 4
        for x in range(w):
            fx = x + 0.5
            idx = row_off + x * 4
            track_cov = _rounded_rect_coverage(fx, fy, 0.5, ty0, float(w) - 0.5, ty1, radius)
            if track_cov <= 0.0:
                continue
            inner_cov = _rounded_rect_coverage(fx, fy, 1.5, ty0 + 1.0, float(w) - 1.5, ty1 - 1.0, max(1.0, radius - 1.0))
            _blend_pixel(buf, idx, rr, rg, rb, track_cov)
            if inner_cov > 0.0:
                _blend_pixel(buf, idx, tr, tg, tb, inner_cov)

            # Segment 1: Light Blue (Ollama / LLM VRAM)
            if llm_clamped > 0.2 and fx <= llm_x1 + 0.5:
                cov_llm = min(track_cov, max(0.0, min(1.0, llm_x1 - fx + 0.5)))
                if cov_llm > 0.0:
                    _blend_pixel(buf, idx, lr, lg, lb, cov_llm)

            # Segment 2: Red (All Other Applications VRAM)
            other_x0 = llm_x1 + sep_gap
            if (total_clamped - llm_clamped) > 0.2 and fx >= other_x0 - 0.5 and fx <= total_x1 + 0.5:
                left_edge = max(0.0, min(1.0, fx - other_x0 + 0.5))
                right_edge = max(0.0, min(1.0, total_x1 - fx + 0.5))
                cov_other = min(track_cov, left_edge, right_edge)
                if cov_other > 0.0:
                    _blend_pixel(buf, idx, or_, og, ob, cov_other)

    return bytes(buf)


def render_sparkline_rgba(
    width: int,
    height: int,
    points: list[float],
    alert_level: str = "ok",
    theme: str = "dark",
) -> bytes:
    """Render single-tone slate-blue/cobalt sparkline strip."""
    w = max(60, int(width))
    h = max(18, int(height))
    buf = bytearray(w * h * 4)

    is_light = theme == "light"
    well_rgb = (248, 250, 252) if is_light else (14, 16, 20)    # #F8FAFC / #0E1014
    bdr_rgb = (226, 232, 240) if is_light else (36, 40, 48)     # #E2E8F0 / rgba(255,255,255,0.06)

    wr, wg, wb = well_rgb
    br, bg_c, bb = bdr_rgb
    for y in range(h):
        row_off = y * w * 4
        is_border_y = y == 0 or y == h - 1
        for x in range(w):
            idx = row_off + x * 4
            if is_border_y or x == 0 or x == w - 1:
                buf[idx] = br
                buf[idx + 1] = bg_c
                buf[idx + 2] = bb
                buf[idx + 3] = 255
            else:
                buf[idx] = wr
                buf[idx + 1] = wg
                buf[idx + 2] = wb
                buf[idx + 3] = 255

    if alert_level == "crit":
        line_rgb = (220, 38, 38) if is_light else (248, 81, 73)
    elif alert_level == "warn":
        line_rgb = (217, 119, 6) if is_light else (210, 153, 34)
    else:
        line_rgb = (37, 99, 235) if is_light else (88, 166, 255)  # #2563EB / #58A6FF

    pts = list(points) if points else [0.0, 0.0]
    if len(pts) == 1:
        pts = [pts[0], pts[0]]

    p_min = min(pts)
    p_max = max(pts)
    top_pad = 4.0
    bot_pad = 3.0
    usable_h = max(4.0, float(h) - top_pad - bot_pad)

    x_start = 6
    x_end = w - 7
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
        norm = max(0.0, min(1.0, val / 100.0))
        if p_max - p_min < 2.0 and p_max < 12.0:
            norm = max(0.08, norm)
        ys.append(top_pad + (1.0 - norm) * usable_h)

    lr, lg, lb = line_rgb
    for i, y_val in enumerate(ys):
        x = x_start + i
        y_top = max(1, int(math.floor(y_val)))
        for y in range(y_top, h - 1):
            depth = (y - y_val) / max(1.0, (h - 1) - y_val)
            alpha = 0.16 * max(0.0, 1.0 - depth)
            if alpha > 0.008:
                _blend_pixel(buf, (y * w + x) * 4, lr, lg, lb, alpha)

        slope = 0.0
        if 0 < i < len(ys) - 1:
            slope = abs(ys[i + 1] - ys[i - 1]) * 0.5
        half_thick = 0.78 + min(1.1, slope * 0.35)
        y_lo = max(1, int(math.floor(y_val - half_thick - 1.0)))
        y_hi = min(h - 2, int(math.ceil(y_val + half_thick + 1.0)))
        for y in range(y_lo, y_hi + 1):
            dist = abs((y + 0.5) - y_val)
            cov = 1.0 if dist <= half_thick else (max(0.0, 1.0 - (dist - half_thick)) if dist < half_thick + 1.0 else 0.0)
            if cov > 0.0:
                _blend_pixel(buf, (y * w + x) * 4, lr, lg, lb, cov)

    # Live tip dot
    tip_x = float(x_end)
    tip_y = ys[-1]
    for y in range(max(1, int(tip_y) - 3), min(h - 1, int(tip_y) + 4)):
        for x in range(max(1, int(tip_x) - 3), min(w - 1, int(tip_x) + 4)):
            d = math.hypot((x + 0.5) - tip_x, (y + 0.5) - tip_y)
            if d <= 1.8:
                _blend_pixel(buf, (y * w + x) * 4, lr, lg, lb, 1.0)
            elif d <= 2.8:
                _blend_pixel(buf, (y * w + x) * 4, lr, lg, lb, 0.35 * (1.0 - (d - 1.8)))

    return bytes(buf)


def rgba_to_ppm(rgba: bytes, width: int, height: int) -> bytes:
    """Convert raw 8-bit RGBA bytes into binary P6 PPM bytes for zero-dependency tk.PhotoImage."""
    w = max(1, int(width))
    h = max(1, int(height))
    rgb = bytearray(rgba)
    del rgb[3::4]
    return f"P6\n{w} {h}\n255\n".encode("ascii") + bytes(rgb)
