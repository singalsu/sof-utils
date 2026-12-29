# SPDX-License-Identifier: BSD-3-Clause
"""Cairo line plots of frequency responses in the sof-ucm plot style.

The renderer only needs pycairo, so the same drawing code makes PNG files
from the command line and draws the GTK4 plot widgets.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

import cairo
import numpy as np

# Categorical series slots in fixed order (light, dark), as in sof-ucm
SERIES_LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2",
                "#ec4647")
SERIES_DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef",
               "#eb6263")
CHROME = {
    False: {"surface": "#ffffff", "ink": "#191919", "ink2": "#666666", "grid": "#e7e7e7",
            "axis": "#c2c2c2"},
    True: {"surface": "#191919", "ink": "#efefef", "ink2": "#9c9c9c", "grid": "#303030",
           "axis": "#474747"},
}


def rgb(hex_str: str) -> Tuple[float, float, float]:
    """Convert #rrggbb to cairo RGB floats."""
    h = hex_str.lstrip("#")
    return int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0


@dataclass
class Curve:
    """One plotted curve. A ``reference`` curve is a thin dashed line in
    the axis ink without a series color."""

    label: str
    x: Sequence[float]
    y: Sequence[float]
    reference: bool = False
    color: Optional[str] = None   # overrides the series slot color


@dataclass
class PlotSpec:
    """Plot title, axes and curves. The x axis is logarithmic."""

    title: str
    curves: List[Curve] = field(default_factory=list)
    x_label: str = "Frequency (Hz)"
    y_label: str = "Magnitude (dB)"
    x_range: Tuple[float, float] = (20.0, 20000.0)
    y_range: Optional[Tuple[float, float]] = None
    y_unit: str = "dB"
    x_log: bool = True
    x_unit: str = "Hz"


def nice_step(span: float, max_ticks: int = 8) -> float:
    """Grid step of 1, 2 or 5 times a power of ten."""
    raw = max(span, 1e-9) / max_ticks
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def auto_y_range(spec: PlotSpec) -> Tuple[float, float]:
    """Y range from the curve values inside the x range."""
    if spec.y_range:
        return spec.y_range
    vals = []
    for cv in spec.curves:
        x = np.asarray(cv.x, dtype=float)
        y = np.asarray(cv.y, dtype=float)
        k = (x >= spec.x_range[0]) & (x <= spec.x_range[1]) & np.isfinite(y) & (y > -150)
        vals.extend(y[k].tolist())
    if not vals:
        return -12.0, 12.0
    lo, hi = min(vals), max(vals)
    lo = max(lo, hi - 90.0)
    if hi - lo < 6.0:
        mid = (hi + lo) / 2.0
        lo, hi = mid - 3.0, mid + 3.0
    step = nice_step(hi - lo)
    return math.floor(lo / step) * step, math.ceil(hi / step) * step


@dataclass
class PlotGeometry:
    """Plot area and axis mapping of the last draw, for hover readouts."""

    x0: float
    y0: float
    x1: float
    y1: float
    ta: float
    tb: float
    d_lo: float
    d_hi: float
    x_log: bool = True

    def tx(self, v: float) -> float:
        """The x axis coordinate of a value, log10 on a log axis."""
        return math.log10(v) if self.x_log else v

    def fx(self, v: float) -> float:
        """Map an x value, e.g. a frequency, to a canvas x coordinate."""
        return self.x0 + (self.tx(v) - self.ta) / (self.tb - self.ta) * (self.x1 - self.x0)

    def fy(self, d: float) -> float:
        """Map a value to a canvas y coordinate, clamped to the area."""
        d = min(max(d, self.d_lo), self.d_hi)
        return self.y1 - (d - self.d_lo) / (self.d_hi - self.d_lo) * (self.y1 - self.y0)

    def fy_curve(self, d: float) -> float:
        """Map a curve value to a canvas y coordinate. A value outside the
        range continues past the plot edge into the clip instead of running
        along it, the loose limit only keeps the coordinate finite."""
        span = self.d_hi - self.d_lo
        d = min(max(d, self.d_lo - 2.0 * span), self.d_hi + 2.0 * span)
        return self.y1 - (d - self.d_lo) / span * (self.y1 - self.y0)

    def x_value(self, x: float) -> float:
        """Map a canvas x coordinate to an x value, e.g. a frequency."""
        t = self.ta + (x - self.x0) / (self.x1 - self.x0) * (self.tb - self.ta)
        return 10 ** t if self.x_log else t


def curve_colors(spec: PlotSpec, dark: bool) -> List[Optional[str]]:
    """Series colors in fixed slot order, None for reference curves."""
    series = SERIES_DARK if dark else SERIES_LIGHT
    colors: List[Optional[str]] = []
    slot = 0
    for cv in spec.curves:
        if cv.reference:
            colors.append(None)
        elif cv.color:
            colors.append(cv.color)
        else:
            colors.append(series[slot % len(series)])
            slot += 1
    return colors


# Ordered ramp for curves of a rising quantity, e.g. the levels of a sweep
RAMP = ("#00a888", "#338ced", "#9887ef", "#e24d8b", "#e76624")


def ramp_colors(n: int) -> List[str]:
    """``n`` colors along RAMP, from the quietest to the loudest."""
    out = []
    for i in range(n):
        t = i / (n - 1) * (len(RAMP) - 1) if n > 1 else 0.0
        k = min(int(t), len(RAMP) - 2)
        a, b = rgb(RAMP[k]), rgb(RAMP[k + 1])
        u = t - k
        out.append("#" + "".join(f"{round(255 * (ca + (cb - ca) * u)):02x}"
                                 for ca, cb in zip(a, b)))
    return out


def _fmt_freq(f: float) -> str:
    return f"{f / 1000:g}k" if f >= 1000 else f"{f:g}"


def draw_plot(cr: cairo.Context, width: float, height: float, spec: Optional[PlotSpec],
              dark: bool = False, hover_x: Optional[float] = None) -> Optional[PlotGeometry]:
    """Draw ``spec`` into a ``width`` x ``height`` area of ``cr``.

    ``hover_x`` draws a crosshair and the curve values at that canvas x
    coordinate. Returns the plot geometry, None if there was no room.
    """
    chrome = CHROME[dark]
    cr.set_source_rgb(*rgb(chrome["surface"]))
    cr.paint()
    if spec is None or not spec.curves:
        return None
    colors = curve_colors(spec, dark)
    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(11)
    title_h = 22.0 if spec.title else 8.0
    x0, y0 = 62.0, 6.0 + title_h
    x1 = width - 14.0
    # Two legend columns for more than three curves, if the labels fit
    entry_w = 24 + max(cr.text_extents(cv.label).x_advance for cv in spec.curves) + 12
    legend_cols = 2 if len(spec.curves) > 3 and 2 * entry_w <= x1 - x0 else 1
    legend_h = 16 * math.ceil(len(spec.curves) / legend_cols) + 6
    y1 = height - 44.0 - legend_h
    if x1 - x0 < 50 or y1 - y0 < 40:
        return None
    xa, xb = spec.x_range
    d_lo, d_hi = auto_y_range(spec)
    if spec.x_log:
        g = PlotGeometry(x0, y0, x1, y1, math.log10(xa), math.log10(xb), d_lo, d_hi)
    else:
        g = PlotGeometry(x0, y0, x1, y1, xa, xb, d_lo, d_hi, x_log=False)

    if spec.title:
        cr.set_font_size(13)
        cr.set_source_rgb(*rgb(chrome["ink"]))
        ext = cr.text_extents(spec.title)
        cr.move_to((x0 + x1 - ext.x_advance) / 2, 18)
        cr.show_text(spec.title)
        cr.set_font_size(11)

    def vline(x: float, color: str) -> None:
        cr.set_source_rgb(*rgb(color))
        cr.move_to(x, y0)
        cr.line_to(x, y1)
        cr.stroke()

    cr.set_line_width(1.0)
    step = nice_step(d_hi - d_lo, max_ticks=10)
    d = math.ceil(d_lo / step - 1e-9) * step
    while d <= d_hi + 1e-9:
        y = round(g.fy(d)) + 0.5
        cr.set_source_rgb(*rgb(chrome["grid"]))
        cr.move_to(x0, y)
        cr.line_to(x1, y)
        cr.stroke()
        lbl = f"{d:g}"
        ext = cr.text_extents(lbl)
        cr.set_source_rgb(*rgb(chrome["ink2"]))
        cr.move_to(x0 - 6 - ext.x_advance, y + ext.height / 2)
        cr.show_text(lbl)
        d += step
    if spec.x_log:
        xticks = []
        decade = 10 ** math.floor(g.ta)
        while decade <= xb:
            xticks += [decade * m for m in (1, 2, 5) if xa <= decade * m <= xb]
            decade *= 10
        xlabels = [_fmt_freq(f) for f in xticks]
    else:
        xstep = nice_step(xb - xa, max_ticks=10)
        xticks = []
        v = math.ceil(xa / xstep - 1e-9) * xstep
        while v <= xb + 1e-9:
            xticks.append(v)
            v += xstep
        xlabels = [f"{v:g}" for v in xticks]
    for f, lbl in zip(xticks, xlabels):
        x = round(g.fx(f)) + 0.5
        vline(x, chrome["grid"])
        ext = cr.text_extents(lbl)
        cr.set_source_rgb(*rgb(chrome["ink2"]))
        cr.move_to(x - ext.x_advance / 2, y1 + 15)
        cr.show_text(lbl)
    cr.set_source_rgb(*rgb(chrome["axis"]))
    cr.rectangle(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1)
    cr.stroke()
    cr.set_source_rgb(*rgb(chrome["ink2"]))
    ext = cr.text_extents(spec.x_label)
    cr.move_to((x0 + x1 - ext.x_advance) / 2, y1 + 31)
    cr.show_text(spec.x_label)
    ext = cr.text_extents(spec.y_label)
    cr.save()
    cr.move_to(16, (y0 + y1 + ext.x_advance) / 2)
    cr.rotate(-math.pi / 2)
    cr.show_text(spec.y_label)
    cr.restore()

    cr.save()
    cr.rectangle(x0, y0, x1 - x0, y1 - y0)
    cr.clip()
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    order = [i for i, c in enumerate(colors) if c is None] + \
        [i for i, c in enumerate(colors) if c]
    for i in order:
        _stroke_curve(cr, g, spec, spec.curves[i], colors[i], chrome)
    cr.restore()

    col_w = (x1 - x0) / legend_cols
    ly = y1 + 52
    for i, cv in enumerate(spec.curves):
        lx = x0 + (i % legend_cols) * col_w
        yy = ly + (i // legend_cols) * 16
        cr.save()
        _set_curve_style(cr, colors[i], chrome)
        cr.move_to(lx, yy - 4)
        cr.line_to(lx + 18, yy - 4)
        cr.stroke()
        cr.restore()
        cr.set_source_rgb(*rgb(chrome["ink"]))
        cr.move_to(lx + 24, yy)
        cr.show_text(cv.label)

    if hover_x is not None and x0 <= hover_x <= x1:
        _draw_hover(cr, g, spec, colors, chrome, hover_x)
    return g


def _set_curve_style(cr, color, chrome) -> None:
    if color is None:
        cr.set_source_rgb(*rgb(chrome["ink2"]))
        cr.set_line_width(1.0)
        cr.set_dash([6.0, 4.0])
    else:
        cr.set_source_rgb(*rgb(color))
        cr.set_line_width(2.0)


def _stroke_curve(cr, g: PlotGeometry, spec: PlotSpec, cv: Curve, color, chrome) -> None:
    x = np.asarray(cv.x, dtype=float)
    y = np.asarray(cv.y, dtype=float)
    k = ((x > 0) | (not spec.x_log)) & np.isfinite(y)
    xa, xb = spec.x_range
    # Keep one point outside the range at both ends for a clean clip
    inside = np.nonzero((x >= xa) & (x <= xb) & k)[0]
    if inside.size == 0:
        return
    i0 = max(inside[0] - 1, 0)
    i1 = min(inside[-1] + 1, x.size - 1)
    cr.save()
    _set_curve_style(cr, color, chrome)
    started = False
    for xv, yv, ok in zip(x[i0:i1 + 1], y[i0:i1 + 1], k[i0:i1 + 1]):
        if not ok:
            started = False
            continue
        if started:
            cr.line_to(g.fx(xv), g.fy_curve(yv))
        else:
            cr.move_to(g.fx(xv), g.fy_curve(yv))
            started = True
    cr.stroke()
    cr.restore()


def _draw_hover(cr, g: PlotGeometry, spec: PlotSpec, colors, chrome, hover_x: float) -> None:
    fh = g.x_value(hover_x)
    xh = round(hover_x) + 0.5
    cr.set_line_width(1.0)
    cr.set_source_rgb(*rgb(chrome["axis"]))
    cr.move_to(xh, g.y0)
    cr.line_to(xh, g.y1)
    cr.stroke()
    lines: List[Tuple[Optional[str], str]] = [(None, f"{fh:.0f} {spec.x_unit}" if spec.x_log
                                              else f"{fh:.1f} {spec.x_unit}")]
    for i, cv in enumerate(spec.curves):
        if colors[i] is None:
            continue
        x = np.asarray(cv.x, dtype=float)
        y = np.asarray(cv.y, dtype=float)
        if x.size == 0 or fh < x[0] or fh > x[-1]:
            continue
        if spec.x_log:
            v = float(np.interp(math.log10(fh), np.log10(np.maximum(x, 1e-9)), y))
        else:
            v = float(np.interp(fh, x, y))
        if not math.isfinite(v):
            continue
        lines.append((colors[i], f"{cv.label}: {v:+.1f} {spec.y_unit}"))
        if not g.d_lo <= v <= g.d_hi:
            continue
        cr.set_source_rgb(*rgb(chrome["surface"]))
        cr.arc(xh, g.fy(v), 5.5, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgb(*rgb(colors[i]))
        cr.arc(xh, g.fy(v), 4.0, 0, 2 * math.pi)
        cr.fill()
    tw = max(cr.text_extents(t).x_advance for _c, t in lines) + 24
    th = 15 * len(lines) + 8
    bx = xh + 10 if xh + 10 + tw < g.x1 else xh - 10 - tw
    by = g.y0 + 6
    cr.set_source_rgb(*rgb(chrome["surface"]))
    cr.rectangle(bx, by, tw, th)
    cr.fill_preserve()
    cr.set_source_rgb(*rgb(chrome["axis"]))
    cr.stroke()
    for j, (color, txt) in enumerate(lines):
        if color:
            cr.set_source_rgb(*rgb(color))
            cr.rectangle(bx + 6, by + 6 + 15 * j, 6, 6)
            cr.fill()
        cr.set_source_rgb(*rgb(chrome["ink"] if color else chrome["ink2"]))
        cr.move_to(bx + (16 if color else 8), by + 15 + 15 * j - 2)
        cr.show_text(txt)


# Sequential color map from low to high values, the viridis anchors
HEAT = ("#440154", "#3b528b", "#21918c", "#5ec962", "#fde725")
HEAT_LINE = "#000000"
HEAT_LINE_HALO = "#ffffff"


def heat_color(t: float) -> Tuple[float, float, float]:
    """Color of ``t`` in 0..1 along HEAT."""
    t = min(max(t, 0.0), 1.0) * (len(HEAT) - 1)
    k = min(int(t), len(HEAT) - 2)
    a, b = rgb(HEAT[k]), rgb(HEAT[k + 1])
    u = t - k
    return tuple(ca + (cb - ca) * u for ca, cb in zip(a, b))


@dataclass
class HeatMarker:
    """A marker on a heat map cell: "x" a cross, "dot" a small dot."""

    x: float
    y: float
    kind: str
    color: str
    label: str = ""


@dataclass
class HeatmapSpec:
    """Cells of value ``z[i][j]`` at x[j], y[i] on a log x axis, NaN cells
    are empty. Markers and a line are drawn over the cells."""

    title: str
    x: Sequence[float]
    y: Sequence[float]
    z: np.ndarray
    z_range: Tuple[float, float]
    z_label: str
    x_label: str = "Frequency (Hz)"
    y_label: str = "Level (dBFS)"
    markers: List[HeatMarker] = field(default_factory=list)
    line: Optional[Curve] = None
    notes: List[str] = field(default_factory=list)


def _edges(v: Sequence[float], log: bool) -> List[float]:
    """Cell edges halfway between the centers, half a step out at the ends."""
    t = [math.log10(a) for a in v] if log else list(v)
    if len(t) == 1:
        e = [t[0] - 0.5, t[0] + 0.5]
    else:
        e = [t[0] - (t[1] - t[0]) / 2] + [(a + b) / 2 for a, b in zip(t, t[1:])] + \
            [t[-1] + (t[-1] - t[-2]) / 2]
    return [10 ** a for a in e] if log else e


def draw_heatmap(cr: cairo.Context, width: float, height: float, spec: HeatmapSpec,
                 dark: bool = False) -> None:
    """Draw ``spec`` into a ``width`` x ``height`` area of ``cr``."""
    chrome = CHROME[dark]
    cr.set_source_rgb(*rgb(chrome["surface"]))
    cr.paint()
    if len(spec.x) == 0 or len(spec.y) == 0:
        return
    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(11)
    title_h = 22.0 if spec.title else 8.0
    legend_h = 16 * (len(spec.notes) + 1) + 6
    bar_w = 70.0
    x0, y0 = 62.0, 6.0 + title_h
    x1, y1 = width - 14.0 - bar_w, height - 44.0 - legend_h
    if x1 - x0 < 50 or y1 - y0 < 40:
        return
    xe = _edges(spec.x, True)
    ye = _edges(spec.y, False)
    g = PlotGeometry(x0, y0, x1, y1, math.log10(xe[0]), math.log10(xe[-1]), ye[0], ye[-1])
    if spec.title:
        cr.set_font_size(13)
        cr.set_source_rgb(*rgb(chrome["ink"]))
        ext = cr.text_extents(spec.title)
        cr.move_to((x0 + x1 - ext.x_advance) / 2, 18)
        cr.show_text(spec.title)
        cr.set_font_size(11)
    z_lo, z_hi = spec.z_range
    z = np.asarray(spec.z, dtype=float)
    for i in range(len(spec.y)):
        for j in range(len(spec.x)):
            v = z[i, j]
            if not math.isfinite(v):
                continue
            cr.set_source_rgb(*heat_color((v - z_lo) / (z_hi - z_lo)))
            xa, xb = g.fx(xe[j]), g.fx(xe[j + 1])
            ya, yb = g.fy(ye[i + 1]), g.fy(ye[i])
            cr.rectangle(xa, ya, xb - xa + 0.5, yb - ya + 0.5)
            cr.fill()
    # Axes: level ticks at the cell centers, frequency ticks 1-2-5
    cr.set_line_width(1.0)
    ystep = max(1, int(math.ceil(len(spec.y) / 12)))
    for v in list(spec.y)[::ystep]:
        lbl = f"{v:g}"
        ext = cr.text_extents(lbl)
        cr.set_source_rgb(*rgb(chrome["ink2"]))
        cr.move_to(x0 - 6 - ext.x_advance, g.fy(v) + ext.height / 2)
        cr.show_text(lbl)
    decade = 10 ** math.floor(g.ta)
    while decade <= xe[-1]:
        for m in (1, 2, 5):
            f = decade * m
            if xe[0] <= f <= xe[-1]:
                x = round(g.fx(f)) + 0.5
                cr.set_source_rgb(*rgb(chrome["axis"]))
                cr.move_to(x, y1)
                cr.line_to(x, y1 + 4)
                cr.stroke()
                lbl = _fmt_freq(f)
                ext = cr.text_extents(lbl)
                cr.set_source_rgb(*rgb(chrome["ink2"]))
                cr.move_to(x - ext.x_advance / 2, y1 + 15)
                cr.show_text(lbl)
        decade *= 10
    cr.set_source_rgb(*rgb(chrome["axis"]))
    cr.rectangle(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1)
    cr.stroke()
    cr.set_source_rgb(*rgb(chrome["ink2"]))
    ext = cr.text_extents(spec.x_label)
    cr.move_to((x0 + x1 - ext.x_advance) / 2, y1 + 31)
    cr.show_text(spec.x_label)
    ext = cr.text_extents(spec.y_label)
    cr.save()
    cr.move_to(16, (y0 + y1 + ext.x_advance) / 2)
    cr.rotate(-math.pi / 2)
    cr.show_text(spec.y_label)
    cr.restore()
    # Markers and the line, clipped to the plot area
    cr.save()
    cr.rectangle(x0, y0, x1 - x0, y1 - y0)
    cr.clip()
    for mk in spec.markers:
        x, y = g.fx(mk.x), g.fy(mk.y)
        cr.set_source_rgb(*rgb(mk.color))
        if mk.kind == "x":
            cr.set_line_width(2.0)
            for dx in (-4.5, 4.5):
                cr.move_to(x - dx, y - 4.5)
                cr.line_to(x + dx, y + 4.5)
            cr.stroke()
        else:
            cr.arc(x, y, 2.0, 0, 2 * math.pi)
            cr.fill()
    if spec.line is not None:
        # Black with a white halo, visible on every cell color and on the
        # empty cells of both themes
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for color, lw in ((HEAT_LINE_HALO, 5.0), (HEAT_LINE, 2.0)):
            cr.set_source_rgb(*rgb(color))
            cr.set_line_width(lw)
            started = False
            for xv, yv in zip(spec.line.x, spec.line.y):
                if not math.isfinite(yv):
                    started = False
                    continue
                if started:
                    cr.line_to(g.fx(xv), g.fy_curve(yv))
                else:
                    cr.move_to(g.fx(xv), g.fy_curve(yv))
                    started = True
            cr.stroke()
    cr.restore()
    # Color bar
    bx0, bx1 = x1 + 16, x1 + 30
    n = 64
    for k in range(n):
        ya = y1 - (k + 1) * (y1 - y0) / n
        cr.set_source_rgb(*heat_color((k + 0.5) / n))
        cr.rectangle(bx0, ya, bx1 - bx0, (y1 - y0) / n + 0.5)
        cr.fill()
    cr.set_source_rgb(*rgb(chrome["axis"]))
    cr.rectangle(bx0 + 0.5, y0 + 0.5, bx1 - bx0 - 1, y1 - y0 - 1)
    cr.stroke()
    zstep = nice_step(z_hi - z_lo, max_ticks=8)
    v = math.ceil(z_lo / zstep - 1e-9) * zstep
    while v <= z_hi + 1e-9:
        y = y1 - (v - z_lo) / (z_hi - z_lo) * (y1 - y0)
        cr.set_source_rgb(*rgb(chrome["ink2"]))
        lbl = f"{v:g}"
        ext = cr.text_extents(lbl)
        cr.move_to(bx1 + 4, y + ext.height / 2)
        cr.show_text(lbl)
        v += zstep
    cr.save()
    ext = cr.text_extents(spec.z_label)
    cr.move_to(width - 8, (y0 + y1 - ext.x_advance) / 2)
    cr.rotate(math.pi / 2)
    cr.show_text(spec.z_label)
    cr.restore()
    # Legend: marker kinds and notes
    ly = y1 + 52
    lx = x0
    seen = []
    for mk in spec.markers:
        if mk.label and (mk.kind, mk.color, mk.label) not in seen:
            seen.append((mk.kind, mk.color, mk.label))
    items = [(k, c, lbl) for k, c, lbl in seen]
    if spec.line is not None:
        items.append(("line", HEAT_LINE, spec.line.label))
    for kind, color, lbl in items:
        cr.set_source_rgb(*rgb(color))
        if kind == "x":
            cr.set_line_width(2.0)
            cr.move_to(lx + 4, ly - 8)
            cr.line_to(lx + 12, ly)
            cr.move_to(lx + 12, ly - 8)
            cr.line_to(lx + 4, ly)
            cr.stroke()
        elif kind == "line":
            for c, lw in ((HEAT_LINE_HALO, 5.0), (HEAT_LINE, 2.0)):
                cr.set_source_rgb(*rgb(c))
                cr.set_line_width(lw)
                cr.move_to(lx, ly - 4)
                cr.line_to(lx + 18, ly - 4)
                cr.stroke()
        else:
            # Dots are drawn on the cells, show them on a mid cell color
            cr.set_source_rgb(*heat_color(0.5))
            cr.rectangle(lx + 2, ly - 10, 14, 12)
            cr.fill()
            cr.set_source_rgb(*rgb(color))
            cr.arc(lx + 9, ly - 4, 2.0, 0, 2 * math.pi)
            cr.fill()
        cr.set_source_rgb(*rgb(chrome["ink"]))
        cr.move_to(lx + 24, ly)
        cr.show_text(lbl)
        lx += 24 + cr.text_extents(lbl).x_advance + 22
    for k, note in enumerate(spec.notes):
        cr.set_source_rgb(*rgb(chrome["ink2"]))
        cr.move_to(x0, ly + 16 * (k + 1))
        cr.show_text(note)


def save_png(spec, path: str, width: int = 800, height: int = 560,
             dark: bool = False) -> None:
    """Render ``spec``, a PlotSpec or a HeatmapSpec, to a PNG file."""
    surface = cairo.ImageSurface(cairo.FORMAT_RGB24, width, height)
    cr = cairo.Context(surface)
    if isinstance(spec, HeatmapSpec):
        draw_heatmap(cr, width, height, spec, dark)
    else:
        draw_plot(cr, width, height, spec, dark)
    surface.flush()
    surface.write_to_png(path)


def measurement_spec(resp, title: str) -> PlotSpec:
    """Plot of measured responses aligned to 0 dB at 1 kHz."""
    m = resp.aligned()
    labels = resp.labels or [f"trace {i + 1}" for i in range(m.shape[1])]
    curves = [Curve(labels[i], resp.f, m[:, i]) for i in range(m.shape[1])]
    return PlotSpec(title, curves, x_range=(float(resp.f[0]), float(resp.f[-1])))


def level_at(f, y, f0: float = 1000.0) -> float:
    """Value of the curve ``y`` at ``f0`` Hz, interpolated on a log
    frequency axis."""
    f = np.asarray(f, dtype=float)
    y = np.asarray(y, dtype=float)
    k = (f > 0) & np.isfinite(y)
    return float(np.interp(np.log10(f0), np.log10(f[k]), y[k]))


def aligned_curve(label: str, f, y, f0: float = 1000.0) -> Curve:
    """Curve offset to 0 dB at ``f0`` Hz, the level at ``f0`` in the label."""
    lev = level_at(f, y, f0)
    shown = round(lev, 1) + 0.0  # no "-0.0"
    return Curve(f"{label} ({shown:+.1f} dB at {f0 / 1000:g} kHz)", f, np.asarray(y) - lev)


def measured_spec(f, m_db, m_db_s, t_db=None,
                  label: str = "Average of the measurements") -> PlotSpec:
    """The measured response that the EQ design uses, its smoothed version
    and the target response. The smoothed response is aligned to 0 dB at
    1 kHz and the measured one moved by the same offset, the narrow peaks
    and dips of the measured response would make its own 1 kHz level a
    random offset."""
    lev = level_at(f, m_db_s)
    shown = round(lev, 1) + 0.0  # no "-0.0"
    curves = [Curve(f"{label} ({shown:+.1f} dB at 1 kHz)", f, np.asarray(m_db) - lev),
              Curve("Smoothed", f, np.asarray(m_db_s) - lev)]
    if t_db is not None:
        curves.append(Curve("Target", f, np.asarray(t_db) - level_at(f, t_db), reference=True))
    return PlotSpec("Measured response used for the EQ design", curves,
                    x_range=(20.0, 20000.0))


def design_specs(eq) -> List[Tuple[str, PlotSpec]]:
    """Plots of an EQ design: (file stem, spec) pairs."""
    f = eq.f
    xr = (20.0, 20000.0)
    return [
        ("measured", measured_spec(f, eq.m_db, eq.m_db_s, eq.t_db)),
        ("target_vs_achieved", PlotSpec("EQ target vs. achieved response, aligned at 1 kHz", [
            aligned_curve("Target", f, eq.err_db_s), aligned_curve("Combined", f, eq.tot_eq_db),
            aligned_curve("IIR", f, eq.iir_eq_db), aligned_curve("FIR", f, eq.fir_eq_db)]
            + ([Curve("Fit target, limited", f, eq.fit_target_db
                      - level_at(f, eq.fit_target_db), reference=True)]
               if eq.fit_target_db is not None else []),
            x_range=xr)),
        ("equalized", PlotSpec("Simulated equalized response", [
            Curve("Raw", f, eq.m_eqd), Curve("Smoothed", f, eq.m_eqd_s),
            Curve("Target", f, eq.t_db, reference=True)], x_range=xr)),
        ("difference", PlotSpec("Response difference to target", [
            Curve("Smoothed - target", f, eq.m_eqd_s - eq.t_db)], x_range=xr,
            y_range=(-10.0, 10.0))),
    ]


def thd_specs(res, title: str = "") -> List[Tuple[str, PlotSpec]]:
    """Plots of a distortion sweep (thd.ThdResult): the distortion of each
    level and the distortion limit, as (file stem, spec) pairs."""
    from . import thd

    name = thd.metric_name(res.metric)
    lo = min(res.freqs) / 1.25 if res.freqs else 20.0
    hi = max(res.freqs) * 1.25 if res.freqs else 20000.0
    xr = (max(lo, 20.0), min(hi, 20000.0))
    curves = []
    for level, color in zip(res.levels_db, ramp_colors(len(res.levels_db))):
        pts = sorted((p for p in res.points if p.level_db == level
                      and p.status not in (thd.NO_TONE, thd.CLIP)), key=lambda p: p.freq)
        if pts:
            curves.append(Curve(f"{level:+g} dBFS", [p.freq for p in pts],
                                [thd.db(p.metric(res.metric)) for p in pts], color=color))
    thr = thd.pct_to_db(res.threshold_pct)
    curves.append(Curve(f"threshold {res.threshold_pct:g} %", list(xr), [thr, thr],
                        reference=True))
    suffix = f": {title}" if title else ""
    dist = PlotSpec(f"{name} of each level{suffix}", curves, x_range=xr,
                    y_label=f"{name} (dB)")
    lims = res.limits()
    top = max(res.levels_db) if res.levels_db else 0.0
    bottom = min(res.levels_db) if res.levels_db else -30.0
    lim_curve = Curve("distortion limit", [lim.freq for lim in lims],
                      [lim.level_db if lim.level_db is not None else math.nan for lim in lims])
    limit = PlotSpec(f"Highest level under {res.threshold_pct:g} % {name}{suffix}",
                     [lim_curve, Curve("highest measured level", list(xr), [top, top],
                                       reference=True)],
                     x_range=xr, y_label="Level (dBFS)", y_unit="dBFS",
                     y_range=(math.floor(bottom / 6.0) * 6.0 - 6.0, 6.0))
    return [("distortion", dist), ("limit", limit), ("map", thd_heatmap_spec(res, title))]


def thd_heatmap_spec(res, title: str = "") -> HeatmapSpec:
    """Heat map of a distortion sweep: the distortion of every frequency and
    level, the stopped, noisy and buzz points and the distortion limit."""
    from . import thd

    name = thd.metric_name(res.metric)
    freqs, levels = list(res.freqs), list(res.levels_db)
    z = np.full((len(levels), len(freqs)), np.nan)
    markers = []
    for p in res.points:
        if p.freq not in freqs or p.level_db not in levels:
            continue
        i, j = levels.index(p.level_db), freqs.index(p.freq)
        v = p.metric(res.metric)
        if v > 0 and math.isfinite(v):
            z[i, j] = thd.db(v)
        if p.status in (thd.FAIL, thd.CLIP):
            markers.append(HeatMarker(p.freq, p.level_db, "x", "#ec4647",
                                      "stopped" if p.status == thd.FAIL else "mic clips"))
        elif p.status in (thd.NOISY, thd.NO_TONE):
            markers.append(HeatMarker(p.freq, p.level_db, "dot", "#ffffff", "noisy"))
        elif p.status == thd.BUZZ:
            markers.append(HeatMarker(p.freq, p.level_db, "dot", "#ff9f1a", "buzz"))
    lims = res.limits()
    line = Curve("distortion limit", [lim.freq for lim in lims],
                 [lim.level_db if lim.level_db is not None else math.nan for lim in lims])
    suffix = f": {title}" if title else ""
    return HeatmapSpec(f"{name} of each frequency and level{suffix}", freqs, levels, z,
                       (-70.0, -10.0), f"{name} (dB)", markers=markers, line=line,
                       notes=[f"Threshold {res.threshold_pct:g} % "
                              f"({thd.pct_to_db(res.threshold_pct):.1f} dB), empty cells "
                              "were not played"])


def drc_specs(prop, title: str = "") -> List[Tuple[str, PlotSpec]]:
    """Plots of a DRC proposal (drc_design.Proposal): the full scale output
    of each design against the allowed level, and the crossover bands and
    the static curves of the recommended design."""
    from . import drc_design as dd

    suffix = f": {title}" if title else ""
    rec = prop.recommended
    curves = []
    for d in prop.designs:
        label = "DRC" if d.num_bands == 1 else f"{d.num_bands} bands"
        if d is rec:
            label += " (selected)" if prop.selected else " (recommended)"
        curves.append(Curve(label, d.f, d.output_db))
    eq = bool(prop.designs) and prop.designs[0].eq
    if prop.designs:
        d0 = prop.designs[0]
        curves.append(Curve("allowed: distortion limit - margin", d0.f, d0.allowed_db,
                            reference=True))
        if d0.input_model == "programme":
            curves.append(Curve("DRC input: 1/3 octave peaks of the programme signal",
                                d0.f, d0.input_db, color="#8a8a8a"))
        elif eq:
            curves.append(Curve("DRC input: full scale through the EQ", d0.f, d0.input_db,
                                color="#8a8a8a"))
    lo = min(prop.freqs) / 1.25
    hi = max(prop.freqs) * 1.25
    xr = (max(lo, 20.0), min(hi, 20000.0))
    bottom = min(min(prop.levels), *(float(np.min(d.output_db)) for d in prop.designs))
    if prop.designs and prop.designs[0].input_model == "programme":
        what = "Output for the full scale programme signal, 1/3 octave peaks"
    else:
        what = "Output for a full scale sine through the EQ" if eq else "Output at full scale input"
    out = [("output", PlotSpec(f"{what}{suffix}", curves, x_range=xr,
                               y_label="Level (dBFS)", y_unit="dBFS",
                               y_range=(math.floor(bottom / 6.0) * 6.0 - 6.0, 3.0)))]
    if rec is None:
        return out
    if rec.num_bands > 1:
        f = np.geomspace(20.0, 20000.0, 400)
        mags = dd.band_mags(f, rec.crossovers)
        with np.errstate(divide="ignore"):
            bands = [Curve(f"band {i + 1}", f, 20 * np.log10(m)) for i, m in enumerate(mags)]
            bands.append(Curve("sum of the bands", f, 20 * np.log10(np.sum(mags, axis=0)),
                               reference=True))
        out.append(("bands", PlotSpec(f"Crossover bands, {rec.num_bands} bands{suffix}",
                                      bands, y_range=(-30.0, 6.0))))
    x = np.linspace(-60.0, 0.0, 241)
    static = []
    for i, b in enumerate(rec.bands):
        c = b.coefs()
        y = x if c is None else np.array([c.output_db(v) for v in x])
        name = "DRC" if rec.num_bands == 1 else f"band {i + 1}"
        static.append(Curve(name + ("" if c else " (off)"), x, y))
    static.append(Curve("no DRC", x, x, reference=True))
    out.append(("curves", PlotSpec(f"DRC static curves{suffix}", static, x_range=(-60.0, 0.0),
                                   x_label="Input level (dBFS)", y_label="Output level (dBFS)",
                                   y_unit="dBFS", x_log=False, x_unit="dBFS",
                                   y_range=(-60.0, 6.0))))
    return out
