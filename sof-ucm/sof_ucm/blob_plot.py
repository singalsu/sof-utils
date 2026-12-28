# SPDX-License-Identifier: BSD-3-Clause
"""GTK4 window that plots decoded SOF EQ IIR / EQ FIR / DRC / MBDRC / TDFB blobs.

EQ blobs are shown as the magnitude response of each audio channel versus
frequency, DRC blobs as the static compression curve (output peak level
versus input peak level in dBFS), multiband DRC blobs as the crossover band
responses and the static curve of each band DRC, and TDFB blobs as polar
beam patterns.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, List, Optional, Sequence, Tuple

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from .drc_blob import DrcBlob, static_curve_db  # noqa: E402
from .eq_blob import (  # noqa: E402
    EQ_KIND_FIR,
    EqBlob,
    EqBlobError,
    channel_magnitudes_db,
    log_freqs,
    magnitude_db,
)
from .mbdrc_blob import (  # noqa: E402
    MbdrcBlob,
    band_responses,
    cascade_response,
    crossover_freqs,
)
from .sof_blob import SofBlob, decode_sof_blob  # noqa: E402
from .tdfb_blob import (  # noqa: E402
    POLAR_FREQS,
    TdfbBlob,
    beam_pattern_db,
    channel_groups,
    mic_spacing,
    silent_channels,
    with_mic_spacing,
)

RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000, 96000, 192000)

# Categorical series slots in fixed order (light, dark).
_SERIES_LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")
_SERIES_DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
_CHROME = {
    False: {"surface": "#ffffff", "ink": "#191919", "ink2": "#666666", "grid": "#e7e7e7", "axis": "#c2c2c2"},
    True: {"surface": "#191919", "ink": "#efefef", "ink2": "#9c9c9c", "grid": "#303030", "axis": "#474747"},
}


def _rgb(hex_str: str) -> Tuple[float, float, float]:
    h = hex_str.lstrip("#")
    return int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0


@dataclass
class PlotCurve:
    """One plotted curve with its legend label.

    ``db`` holds the y values. A ``reference`` curve (such as the 1:1 line
    of a DRC plot) is drawn as a thin dashed line in the axis ink, takes no
    series color and is left out of the hover readout.
    """
    label: str
    db: List[float]
    channels: str = ""
    reference: bool = False


def _fmt_freq(f: float) -> str:
    return f"{f:.0f} Hz"


def _fmt_eq_value(cv: PlotCurve, _x: float, y: float) -> str:
    return f"ch {cv.channels}: {y:+.2f} dB"


@dataclass
class PlotSpec:
    """What to draw: x values, curves and the axis setup."""
    xs: List[float]
    curves: List[PlotCurve]
    x_log: bool = True
    x_label: str = "Frequency (Hz)"
    y_label: str = "Magnitude (dB)"
    y_range: Optional[Tuple[float, float]] = None
    markers: List[Tuple[float, str]] = field(default_factory=list)
    hover_x: Callable[[float], str] = _fmt_freq
    hover_value: Callable[[PlotCurve, float, float], str] = _fmt_eq_value


# A response below this everywhere is silent, e.g. an all-zero FIR
SILENT_DB = -150.0


def group_channel_curves(blob: EqBlob, freqs: Sequence[float], fs: float) -> List[PlotCurve]:
    """Build one curve per distinct response, labelled with its channels.

    Channels that share a response would draw on top of each other, so
    they are merged into a single legend entry such as ``ch 0,1: resp 0``.
    """
    mags = channel_magnitudes_db(blob, freqs, fs)
    groups: List[Tuple[int, List[int]]] = []
    for ch in range(blob.channels_in_config):
        resp = blob.response_for_channel(ch)
        key = -1 if resp is None else resp.index
        for g in groups:
            if g[0] == key:
                g[1].append(ch)
                break
        else:
            groups.append((key, [ch]))
    curves: List[PlotCurve] = []
    for key, chans in groups:
        chs = ",".join(str(c) for c in chans)
        if key < 0:
            label = f"ch {chs}: bypass"
        else:
            label = f"ch {chs}: resp {key} ({blob.responses[key].describe(blob.kind)})"
        if all(v <= SILENT_DB for v in mags[chans[0]]):
            # Drawn at the bottom of the axis, which the other curves set
            label += ", silent (all-zero response)"
        curves.append(PlotCurve(label=label, db=mags[chans[0]], channels=chs))
    return curves


def eq_plot_spec(blob: EqBlob, fs: float) -> PlotSpec:
    """Plot setup for an EQ blob: per-channel magnitude responses."""
    freqs = log_freqs(fs, n=400)
    return PlotSpec(xs=freqs, curves=group_channel_curves(blob, freqs, fs))


def _fmt_level(x: float) -> str:
    return f"in {x:.1f} dBFS"


def _fmt_drc_value(_cv: PlotCurve, x: float, y: float) -> str:
    return f"out {y:.1f} dBFS, gain {y - x:+.1f} dB"


def drc_plot_spec(blob: DrcBlob) -> PlotSpec:
    """Plot setup for a DRC blob: static curve with a 1:1 reference line."""
    x_lo = min(-90.0, 10.0 * math.floor((blob.db_threshold - 20.0) / 10.0))
    n = int(round(-x_lo / 0.25))
    xs = [x_lo + 0.25 * i for i in range(n + 1)]
    ys = static_curve_db(blob, xs)
    label = "DRC output peak level" if blob.enabled else "DRC disabled: pass-through"
    curves = [PlotCurve(label=label, db=ys), PlotCurve(label="1:1", db=list(xs), reference=True)]
    y_lo = 10.0 * math.floor(min(min(ys), x_lo) / 10.0)
    y_hi = 10.0 * math.ceil(max(max(ys), 0.0) / 10.0)
    markers: List[Tuple[float, str]] = []
    if blob.enabled:
        markers = [(blob.db_threshold, "threshold"), (blob.db_threshold + blob.db_knee, "knee end")]
    return PlotSpec(
        xs=xs, curves=curves, x_log=False,
        x_label="Input peak level (dBFS)", y_label="Output peak level (dBFS)",
        y_range=(y_lo, y_hi), markers=markers,
        hover_x=_fmt_level, hover_value=_fmt_drc_value,
    )


def _nice_step(span: float, max_ticks: int = 8) -> float:
    for s in (1, 2, 3, 5, 10, 20, 30, 50, 100):
        if span / s <= max_ticks:
            return float(s)
    return 200.0


class BlobPlot(Gtk.DrawingArea):
    """XY plot (log or linear x axis) with legend, markers and hover readout."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(640)
        self.set_content_height(360)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.spec: Optional[PlotSpec] = None
        self._hover_x: Optional[float] = None
        self.set_draw_func(self._on_draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    @property
    def curves(self) -> List[PlotCurve]:
        return self.spec.curves if self.spec else []

    def set_spec(self, spec: PlotSpec) -> None:
        self.spec = spec
        self.queue_draw()

    def _on_motion(self, _c: Gtk.EventControllerMotion, x: float, _y: float) -> None:
        self._hover_x = x
        self.queue_draw()

    def _on_leave(self, _c: Gtk.EventControllerMotion) -> None:
        self._hover_x = None
        self.queue_draw()

    def _is_dark(self) -> bool:
        try:
            c = self.get_color()
            return (0.2126 * c.red + 0.7152 * c.green + 0.0722 * c.blue) > 0.5
        except Exception:
            return False

    def _y_range(self, spec: PlotSpec) -> Tuple[float, float]:
        if spec.y_range:
            return spec.y_range
        vals = [v for cv in spec.curves for v in cv.db if v > SILENT_DB]
        if not vals:
            # Silent (e.g. all-zero FIR) curves at the dB floor: show them there
            low = [v for cv in self.curves for v in cv.db if math.isfinite(v)]
            if low:
                return math.floor(min(low) / 10.0) * 10.0 - 10.0, 10.0
            return -12.0, 12.0
        lo, hi = min(vals), max(vals)
        lo = max(lo, hi - 90.0)
        if hi - lo < 6.0:
            mid = (hi + lo) / 2.0
            lo, hi = mid - 3.0, mid + 3.0
        step = _nice_step(hi - lo)
        return math.floor(lo / step) * step, math.ceil(hi / step) * step

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        dark = self._is_dark()
        chrome = _CHROME[dark]
        series = _SERIES_DARK if dark else _SERIES_LIGHT
        cr.set_source_rgb(*_rgb(chrome["surface"]))
        cr.paint()
        spec = self.spec
        if spec is None or not spec.xs or not spec.curves:
            return

        # Series colors in fixed slot order; reference curves take none.
        colors: List[Optional[str]] = []
        slot = 0
        for cv in spec.curves:
            if cv.reference:
                colors.append(None)
            else:
                colors.append(series[slot % len(series)])
                slot += 1

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(11)
        legend_h = 16 * len(spec.curves) + 6
        x0, y0 = 62.0, 12.0
        x1, y1 = width - 14.0, height - 44.0 - legend_h
        if x1 - x0 < 50 or y1 - y0 < 40:
            return
        xa, xb = spec.xs[0], spec.xs[-1]
        if spec.x_log:
            ta, tb = math.log10(xa), math.log10(xb)
        else:
            ta, tb = xa, xb
        d_lo, d_hi = self._y_range(spec)

        def fx(v: float) -> float:
            t = math.log10(v) if spec.x_log else v
            return x0 + (t - ta) / (tb - ta) * (x1 - x0)

        def dy(d: float) -> float:
            d = min(max(d, d_lo), d_hi)
            return y1 - (d - d_lo) / (d_hi - d_lo) * (y1 - y0)

        # Curves continue past the plot edge into the clip instead of
        # running along it. The loose limit only keeps the coordinates of
        # values such as the -200 dB floor finite and small.
        d_span = d_hi - d_lo

        def dy_curve(d: float) -> float:
            d = min(max(d, d_lo - 2.0 * d_span), d_hi + 2.0 * d_span)
            return y1 - (d - d_lo) / d_span * (y1 - y0)

        def vline(x: float, color: str) -> None:
            cr.set_source_rgb(*_rgb(color))
            cr.move_to(x, y0)
            cr.line_to(x, y1)
            cr.stroke()

        def xtick_label(x: float, lbl: str) -> None:
            ext = cr.text_extents(lbl)
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.move_to(x - ext.x_advance / 2, y1 + 15)
            cr.show_text(lbl)

        # Grid and tick labels
        cr.set_line_width(1.0)
        step = _nice_step(d_hi - d_lo, max_ticks=10)
        d = math.ceil(d_lo / step - 1e-9) * step
        while d <= d_hi + 1e-9:
            y = round(dy(d)) + 0.5
            cr.set_source_rgb(*_rgb(chrome["grid"]))
            cr.move_to(x0, y)
            cr.line_to(x1, y)
            cr.stroke()
            lbl = f"{d:g}"
            ext = cr.text_extents(lbl)
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.move_to(x0 - 6 - ext.x_advance, y + ext.height / 2)
            cr.show_text(lbl)
            d += step
        if spec.x_log:
            decade = 10 ** math.floor(ta)
            while decade <= xb:
                for m in (1, 2, 5):
                    f = decade * m
                    if xa <= f <= xb:
                        x = round(fx(f)) + 0.5
                        vline(x, chrome["grid"])
                        xtick_label(x, f"{f / 1000:g}k" if f >= 1000 else f"{f:g}")
                decade *= 10
        else:
            xstep = _nice_step(xb - xa, max_ticks=10)
            v = math.ceil(xa / xstep) * xstep
            while v <= xb + 1e-9:
                x = round(fx(v)) + 0.5
                vline(x, chrome["grid"])
                xtick_label(x, f"{v:g}")
                v += xstep
        cr.set_source_rgb(*_rgb(chrome["axis"]))
        cr.rectangle(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1)
        cr.stroke()
        cr.set_source_rgb(*_rgb(chrome["ink2"]))
        ext = cr.text_extents(spec.x_label)
        cr.move_to((x0 + x1 - ext.x_advance) / 2, y1 + 31)
        cr.show_text(spec.x_label)
        ext = cr.text_extents(spec.y_label)
        cr.save()
        cr.move_to(16, (y0 + y1 + ext.x_advance) / 2)
        cr.rotate(-math.pi / 2)
        cr.show_text(spec.y_label)
        cr.restore()

        # Markers: dashed vertical hairlines with a label at the bottom
        for mx, mlbl in spec.markers:
            if not xa <= mx <= xb:
                continue
            x = round(fx(mx)) + 0.5
            cr.save()
            cr.set_dash([4.0, 3.0])
            vline(x, chrome["ink2"])
            cr.restore()
            ext = cr.text_extents(mlbl)
            cr.set_source_rgb(*_rgb(chrome["surface"]))
            cr.rectangle(x + 3, y1 - 18, ext.x_advance + 4, 14)
            cr.fill()
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.move_to(x + 5, y1 - 7)
            cr.show_text(mlbl)

        # Curves: references first (thin dashed), then 2 px series lines
        cr.save()
        cr.rectangle(x0, y0, x1 - x0, y1 - y0)
        cr.clip()
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        order = [i for i, c in enumerate(colors) if c is None] + [i for i, c in enumerate(colors) if c]
        for i in order:
            cv = spec.curves[i]
            cr.save()
            if colors[i] is None:
                cr.set_source_rgb(*_rgb(chrome["ink2"]))
                cr.set_line_width(1.0)
                cr.set_dash([6.0, 4.0])
            else:
                cr.set_source_rgb(*_rgb(colors[i]))
                cr.set_line_width(2.0)
            for k, (xv, v) in enumerate(zip(spec.xs, cv.db)):
                if k == 0:
                    cr.move_to(fx(xv), dy_curve(v))
                else:
                    cr.line_to(fx(xv), dy_curve(v))
            cr.stroke()
            cr.restore()
        cr.restore()

        # Legend: swatch + label in text ink
        ly = y1 + 52
        for i, cv in enumerate(spec.curves):
            cr.save()
            if colors[i] is None:
                cr.set_source_rgb(*_rgb(chrome["ink2"]))
                cr.set_line_width(1.0)
                cr.set_dash([6.0, 4.0])
            else:
                cr.set_source_rgb(*_rgb(colors[i]))
                cr.set_line_width(2.0)
            cr.move_to(x0, ly + i * 16 - 4)
            cr.line_to(x0 + 18, ly + i * 16 - 4)
            cr.stroke()
            cr.restore()
            cr.set_source_rgb(*_rgb(chrome["ink"]))
            cr.move_to(x0 + 24, ly + i * 16)
            cr.show_text(cv.label)

        # Hover crosshair and readout
        if self._hover_x is not None and x0 <= self._hover_x <= x1:
            t = ta + (self._hover_x - x0) / (x1 - x0) * (tb - ta)
            xv_h = 10 ** t if spec.x_log else t
            k = min(range(len(spec.xs)), key=lambda j: abs(spec.xs[j] - xv_h))
            xh = round(fx(spec.xs[k])) + 0.5
            cr.set_line_width(1.0)
            vline(xh, chrome["axis"])
            lines: List[Tuple[Optional[str], str]] = [(None, spec.hover_x(spec.xs[k]))]
            for i, cv in enumerate(spec.curves):
                if colors[i] is None:
                    continue
                v = cv.db[k]
                # No dot for a value off the plot, the readout shows it
                if d_lo <= v <= d_hi:
                    cr.set_source_rgb(*_rgb(chrome["surface"]))
                    cr.arc(xh, dy(v), 5.5, 0, 2 * math.pi)
                    cr.fill()
                    cr.set_source_rgb(*_rgb(colors[i]))
                    cr.arc(xh, dy(v), 4.0, 0, 2 * math.pi)
                    cr.fill()
                lines.append((colors[i], spec.hover_value(cv, spec.xs[k], v)))
            tw = max(cr.text_extents(t).x_advance for _c, t in lines) + 24
            th = 15 * len(lines) + 8
            bx = xh + 10 if xh + 10 + tw < x1 else xh - 10 - tw
            by = y0 + 6
            cr.set_source_rgb(*_rgb(chrome["surface"]))
            cr.rectangle(bx, by, tw, th)
            cr.fill_preserve()
            cr.set_source_rgb(*_rgb(chrome["axis"]))
            cr.stroke()
            for j, (color, txt) in enumerate(lines):
                if color:
                    cr.set_source_rgb(*_rgb(color))
                    cr.rectangle(bx + 6, by + 6 + 15 * j, 6, 6)
                    cr.fill()
                cr.set_source_rgb(*_rgb(chrome["ink"] if color else chrome["ink2"]))
                cr.move_to(bx + (16 if color else 8), by + 15 + 15 * j - 2)
                cr.show_text(txt)


def describe_eq_blob(blob: EqBlob) -> str:
    """Multi-line text summary of a decoded EQ blob."""
    kind = "EQ FIR" if blob.kind == EQ_KIND_FIR else "EQ IIR"
    out = [
        f"{kind}: {blob.size} bytes, {blob.channels_in_config} channels, "
        f"{len(blob.responses)} responses",
        "assign_response: " + " ".join(str(a) for a in blob.assign_response),
    ]
    for r in blob.responses:
        out.append(f"  resp {r.index}: {r.describe(blob.kind)}")
    return "\n".join(out)


def describe_drc_blob(blob: DrcBlob, fs: int) -> str:
    """Multi-line text summary of a decoded DRC blob at sample rate ``fs``.

    The attack and release times are stored as frames computed for 48 kHz
    by the tune, so they scale with the stream rate; the pre-delay is in
    seconds and converted at the stream rate by the firmware.
    """
    zones = " / ".join(f"{v:.0f}" for v in blob.release_zone_ms(fs))
    return "\n".join([
        f"DRC: {'enabled' if blob.enabled else 'disabled (pass-through)'}, {blob.size} bytes",
        f"threshold {blob.db_threshold:.1f} dB, knee {blob.db_knee:.1f} dB, ratio {blob.ratio:.1f}",
        f"master gain {blob.master_gain_db:.2f} dB = post gain {blob.post_gain_db:.2f} dB"
        f" + makeup {blob.makeup_gain_db:.2f} dB",
        f"attack {blob.attack_ms(fs):.1f} ms, release zones {zones} ms (at {fs / 1000:g} kHz),"
        f" pre-delay {1000.0 * blob.pre_delay_time:.1f} ms",
    ])


# ---------------------------------------------------------------------------
# Multiband DRC
# ---------------------------------------------------------------------------

# A response within this from 0 dB everywhere is flat
FLAT_DB = 0.05

# Default magnitude range of the multiband DRC crossover plot (dB)
MBDRC_XOVER_DB_RANGE = (-40.0, 10.0)


def _fmt_band_value(cv: PlotCurve, _x: float, y: float) -> str:
    return f"{cv.channels}: {y:+.2f} dB"


def mbdrc_crossover_spec(blob: MbdrcBlob, fs: float) -> PlotSpec:
    """Plot setup for the crossover of a multiband DRC blob: the magnitude
    response of each band, the emphasis and de-emphasis EQ when enabled and
    the sum of the bands, with the crossover frequencies marked."""
    freqs = log_freqs(fs, n=400)
    bands = band_responses(blob, freqs, fs)
    curves = [PlotCurve(label=blob.band_name(b), db=magnitude_db(bands[b]), channels=f"band {b}")
              for b in range(blob.num_bands)]
    if blob.enable_emp_deemp:
        for what, where, bqs in (("emphasis", "before the crossover", blob.emphasis),
                                 ("de-emphasis", "after the band sum", blob.deemphasis)):
            db = magnitude_db(cascade_response(bqs, freqs, fs))
            # A flat EQ draws on the 0 dB line over the band pass bands
            flat = ", flat" if all(abs(v) < FLAT_DB for v in db) else ""
            curves.append(PlotCurve(label=f"{what} EQ ({where}{flat})", db=db, channels=what))
    total = [sum(h[i] for h in bands) for i in range(len(freqs))]
    curves.append(PlotCurve(label="sum of bands", db=magnitude_db(total), reference=True))
    markers = [(f, f"{f:.0f} Hz") for f in crossover_freqs(blob, fs)]
    # Keep the pass bands and the emphasis EQ readable: the band stop band
    # roll-off runs off the bottom, the range widens only for an EQ that
    # goes beyond it.
    y_lo, y_hi = MBDRC_XOVER_DB_RANGE
    for cv in curves[blob.num_bands:]:
        if not cv.reference:
            y_lo = min(y_lo, 10.0 * math.floor(min(cv.db) / 10.0))
    y_hi = max(y_hi, 10.0 * math.ceil(max(max(cv.db) for cv in curves) / 10.0))
    return PlotSpec(xs=freqs, curves=curves, markers=markers, y_range=(y_lo, y_hi),
                    hover_value=_fmt_band_value)


def mbdrc_band_groups(blob: MbdrcBlob) -> List[Tuple[DrcBlob, List[int]]]:
    """Group the bands that have the same DRC parameters, their curves
    would draw on top of each other."""
    groups: List[Tuple[DrcBlob, List[int]]] = []
    for b, d in enumerate(blob.drc):
        for g in groups:
            if g[0] == d:
                g[1].append(b)
                break
        else:
            groups.append((d, [b]))
    return groups


def _band_group_name(blob: MbdrcBlob, bands: Sequence[int]) -> str:
    if len(bands) == 1:
        return blob.band_name(bands[0])
    return "bands " + ",".join(str(b) for b in bands)


def _fmt_band_drc_value(cv: PlotCurve, x: float, y: float) -> str:
    return f"{cv.channels}: out {y:.1f} dBFS, gain {y - x:+.1f} dB"


def mbdrc_drc_spec(blob: MbdrcBlob) -> PlotSpec:
    """Plot setup for the band DRCs of a multiband DRC blob: the static curve
    of each band (bands with the same parameters merged) and a 1:1 line."""
    groups = mbdrc_band_groups(blob)
    thresholds = [d.db_threshold for d, _b in groups if d.enabled]
    x_lo = min([-90.0] + [10.0 * math.floor((t - 20.0) / 10.0) for t in thresholds])
    n = int(round(-x_lo / 0.25))
    xs = [x_lo + 0.25 * i for i in range(n + 1)]
    curves: List[PlotCurve] = []
    markers: List[Tuple[float, str]] = []
    for d, bands in groups:
        name = _band_group_name(blob, bands)
        short = ("band " if len(bands) == 1 else "bands ") + ",".join(str(b) for b in bands)
        if d.enabled:
            label = f"{name}: threshold {d.db_threshold:.1f} dB, knee {d.db_knee:.1f} dB, ratio {d.ratio:.1f}"
        else:
            label = f"{name}: DRC disabled, pass-through"
        curves.append(PlotCurve(label=label, db=static_curve_db(d, xs), channels=short))
    if len(set(thresholds)) == 1:
        markers.append((thresholds[0], "threshold"))
    else:
        for d, bands in groups:
            if d.enabled:
                markers.append((d.db_threshold, "thr " + ",".join(str(b) for b in bands)))
    curves.append(PlotCurve(label="1:1", db=list(xs), reference=True))
    ys = [v for cv in curves for v in cv.db]
    y_lo = 10.0 * math.floor(min(min(ys), x_lo) / 10.0)
    y_hi = 10.0 * math.ceil(max(max(ys), 0.0) / 10.0)
    return PlotSpec(
        xs=xs, curves=curves, x_log=False,
        x_label="Band input peak level (dBFS)", y_label="Band output peak level (dBFS)",
        y_range=(y_lo, y_hi), markers=markers,
        hover_x=_fmt_level, hover_value=_fmt_band_drc_value,
    )


def describe_mbdrc_blob(blob: MbdrcBlob, fs: int) -> str:
    """Multi-line text summary of a decoded multiband DRC blob at rate ``fs``.

    As with the DRC, the attack and release times and the crossover
    frequencies are designed for one sample rate and scale with ``fs``.
    """
    fcs = ", ".join(f"{f:.0f}" for f in crossover_freqs(blob, fs)) or "none found"
    emp = "on, the bands see the emphasized signal" if blob.enable_emp_deemp else "off"
    out = [
        f"Multiband DRC: {blob.num_bands} bands, {blob.size} bytes, emphasis EQ {emp}",
        f"crossover at {fcs} Hz (at {fs / 1000:g} kHz)",
    ]
    for d, bands in mbdrc_band_groups(blob):
        name = _band_group_name(blob, bands)
        if not d.enabled:
            out.append(f"{name}: DRC disabled (pass-through)")
            continue
        zones = " / ".join(f"{v:.0f}" for v in d.release_zone_ms(fs))
        out.append(
            f"{name}: threshold {d.db_threshold:.1f} dB, knee {d.db_knee:.1f} dB, "
            f"ratio {d.ratio:.1f}, master gain {d.master_gain_db:.2f} dB, "
            f"attack {d.attack_ms(fs):.1f} ms, release zones {zones} ms, "
            f"pre-delay {1000.0 * d.pre_delay_time:.1f} ms")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# TDFB polar beam pattern
# ---------------------------------------------------------------------------

@dataclass
class PolarSpec:
    """What to draw in a polar plot: curves of dB versus azimuth (degrees)."""
    azimuths: List[float]
    curves: List[PlotCurve]
    steer_az: Optional[float] = None
    floor_db: float = -30.0


def tdfb_angle_label(blob: TdfbBlob, angle_index: Optional[int]) -> str:
    """Combo label for a steer angle (with its enum value) or beam off."""
    if angle_index is None:
        return "beam off (pass-through)"
    a = blob.angles[angle_index]
    lbl = f"az {a.azimuth}°, el {a.elevation}°"
    if blob.angle_enum_mult:
        q, r = divmod(a.azimuth - blob.angle_enum_offs, blob.angle_enum_mult)
        if r == 0 and 0 <= q <= 15:
            lbl += f" (enum {q})"
    return lbl


def tdfb_views(blob: TdfbBlob, angle_index: Optional[int], fs: float) -> List[Tuple[str, str]]:
    """``(id, label)`` choices of what to show for a steer angle.

    ``g<n>``: channel group n at all plot frequencies; ``f<Hz>``: all
    channel groups at one frequency (offered when the groups differ).
    """
    freqs = [f for f in POLAR_FREQS if f < fs / 2]
    groups = channel_groups(blob, angle_index)
    views: List[Tuple[str, str]] = []
    if len(groups) > 1:
        views += [(f"f{int(f)}", f"all channels at {f / 1000:g} kHz") for f in freqs]
    for n, (chs, _filters) in enumerate(groups):
        views.append((f"g{n}", f"ch {','.join(str(c) for c in chs)} at "
                      + ", ".join(f"{f / 1000:g}" for f in freqs) + " kHz"))
    silent = silent_channels(blob, angle_index)
    if silent:
        # No pattern to draw, but the channels are not left out of the list
        views.append(("silent", f"ch {','.join(str(c) for c in silent)} silent ("
                      + ("no microphone" if angle_index is None else "no filters") + ")"))
    return views


def _fmt_polar_value(cv: PlotCurve, _x: float, y: float) -> str:
    return f"{cv.label.split(', peak')[0]}: {y:+.1f} dB"


def tdfb_polar_spec(blob: TdfbBlob, angle_index: Optional[int], view: str, fs: float) -> PolarSpec:
    """Polar plot setup for one steer angle and view id from ``tdfb_views()``."""
    az = [float(a) for a in range(-180, 181)]
    freqs = [f for f in POLAR_FREQS if f < fs / 2]
    groups = channel_groups(blob, angle_index)
    curves: List[PlotCurve] = []
    if view == "silent":
        pass
    elif view.startswith("f"):
        f = float(view[1:])
        for chs, filters in groups:
            chs_s = ",".join(str(c) for c in chs)
            if angle_index is None:
                what = f"mic {filters[0]} pass-through"
            else:
                what = f"{len(filters)} filter{'' if len(filters) == 1 else 's'}"
            curves.append(PlotCurve(
                label=f"ch {chs_s} ({what})",
                db=beam_pattern_db(blob, angle_index, chs[0], f, fs, az), channels=chs_s))
    elif groups:
        n = int(view[1:]) if view.startswith("g") else 0
        chs, _filters = groups[min(n, len(groups) - 1)]
        for f in freqs:
            curves.append(PlotCurve(
                label=f"{f / 1000:g} kHz",
                db=beam_pattern_db(blob, angle_index, chs[0], f, fs, az),
                channels=",".join(str(c) for c in chs)))
    # Peak direction in the legend: the channels of one angle entry may beam
    # to different directions (e.g. +az and -az). Front/back mirror peaks of
    # line arrays tie, prefer the one nearer to 0 degrees.
    for cv in curves:
        k = max(range(len(az)), key=lambda j: (round(cv.db[j], 2), -abs(az[j])))
        cv.label += f", peak {az[k]:g}°"
    steer = None if angle_index is None else float(blob.angles[angle_index].azimuth)
    return PolarSpec(azimuths=az, curves=curves, steer_az=steer)


class PolarPlot(Gtk.DrawingArea):
    """Polar dB plot with 0° at the top and azimuth growing counterclockwise."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(560)
        self.set_content_height(460)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.spec: Optional[PolarSpec] = None
        self._hover: Optional[Tuple[float, float]] = None
        self._geom = (0.0, 0.0, 1.0)
        self.set_draw_func(self._on_draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    @property
    def curves(self) -> List[PlotCurve]:
        return self.spec.curves if self.spec else []

    def set_spec(self, spec: PolarSpec) -> None:
        self.spec = spec
        self.queue_draw()

    def _on_motion(self, _c: Gtk.EventControllerMotion, x: float, y: float) -> None:
        self._hover = (x, y)
        self.queue_draw()

    def _on_leave(self, _c: Gtk.EventControllerMotion) -> None:
        self._hover = None
        self.queue_draw()

    def _is_dark(self) -> bool:
        try:
            c = self.get_color()
            return (0.2126 * c.red + 0.7152 * c.green + 0.0722 * c.blue) > 0.5
        except Exception:
            return False

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        dark = self._is_dark()
        chrome = _CHROME[dark]
        series = _SERIES_DARK if dark else _SERIES_LIGHT
        cr.set_source_rgb(*_rgb(chrome["surface"]))
        cr.paint()
        spec = self.spec
        if spec is None or not spec.curves:
            return
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(11)
        legend_h = 16 * len(spec.curves) + 10
        cx = width / 2.0
        R = min(width / 2.0 - 40.0, (height - legend_h - 40.0) / 2.0)
        if R < 40:
            return
        cy = 20.0 + R
        self._geom = (cx, cy, R)
        top = max(0.0, 5.0 * math.ceil(max(max(c.db) for c in spec.curves) / 5.0))
        lo = spec.floor_db

        def radius(db: float) -> float:
            return R * (min(max(db, lo), top) - lo) / (top - lo)

        def pt(az: float, r: float) -> Tuple[float, float]:
            a = math.radians(az)
            return cx - r * math.sin(a), cy - r * math.cos(a)

        # Rings every 10 dB and spokes every 30 degrees
        cr.set_line_width(1.0)
        d = math.ceil(lo / 10.0) * 10.0
        while d <= top + 1e-9:
            cr.set_source_rgb(*_rgb(chrome["axis"] if abs(d - top) < 1e-9 else chrome["grid"]))
            # The previous label leaves a current point, start a new subpath
            # so that no line is drawn from it to the ring
            cr.new_sub_path()
            cr.arc(cx, cy, radius(d), 0, 2 * math.pi)
            cr.stroke()
            lbl = f"{d:g} dB"
            x, y = pt(15.0, radius(d))
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.move_to(x + 2, y + 4)
            cr.show_text(lbl)
            d += 10.0
        for az in range(-150, 181, 30):
            cr.set_source_rgb(*_rgb(chrome["grid"]))
            cr.move_to(cx, cy)
            cr.line_to(*pt(az, R))
            cr.stroke()
            lbl = f"{az}°"
            ext = cr.text_extents(lbl)
            x, y = pt(az, R + 16)
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.move_to(x - ext.x_advance / 2, y + ext.height / 2)
            cr.show_text(lbl)

        # Steer direction: dashed spoke
        if spec.steer_az is not None:
            cr.save()
            cr.set_dash([4.0, 3.0])
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.move_to(cx, cy)
            cr.line_to(*pt(spec.steer_az, R))
            cr.stroke()
            cr.restore()

        # Curves, 2 px, fixed slot order
        cr.save()
        cr.new_path()
        cr.arc(cx, cy, R + 1, 0, 2 * math.pi)
        cr.clip()
        cr.set_line_width(2.0)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for i, cv in enumerate(spec.curves):
            cr.set_source_rgb(*_rgb(series[i % len(series)]))
            for k, (az, v) in enumerate(zip(spec.azimuths, cv.db)):
                x, y = pt(az, radius(v))
                if k == 0:
                    cr.move_to(x, y)
                else:
                    cr.line_to(x, y)
            cr.stroke()
        cr.restore()

        # Legend below the plot
        ly = cy + R + 34
        lx = 20.0
        if spec.steer_az is not None:
            cr.save()
            cr.set_dash([4.0, 3.0])
            cr.set_source_rgb(*_rgb(chrome["ink2"]))
            cr.set_line_width(1.0)
            lbl = f"angle entry {spec.steer_az:g}°"
            ext = cr.text_extents(lbl)
            x = width - 20 - ext.x_advance - 24
            cr.move_to(x, ly - 4)
            cr.line_to(x + 18, ly - 4)
            cr.stroke()
            cr.restore()
            cr.set_source_rgb(*_rgb(chrome["ink"]))
            cr.move_to(x + 24, ly)
            cr.show_text(lbl)
        for i, cv in enumerate(spec.curves):
            cr.set_source_rgb(*_rgb(series[i % len(series)]))
            cr.set_line_width(2.0)
            cr.move_to(lx, ly + i * 16 - 4)
            cr.line_to(lx + 18, ly + i * 16 - 4)
            cr.stroke()
            cr.set_source_rgb(*_rgb(chrome["ink"]))
            cr.move_to(lx + 24, ly + i * 16)
            cr.show_text(cv.label)

        # Hover: spoke at the pointer azimuth and readout box
        if self._hover is not None:
            hx, hy = self._hover
            if math.hypot(hx - cx, hy - cy) <= R + 20:
                az_h = math.degrees(math.atan2(-(hx - cx), -(hy - cy)))
                k = min(range(len(spec.azimuths)), key=lambda j: abs(spec.azimuths[j] - az_h))
                azk = spec.azimuths[k]
                cr.set_source_rgb(*_rgb(chrome["axis"]))
                cr.set_line_width(1.0)
                cr.move_to(cx, cy)
                cr.line_to(*pt(azk, R))
                cr.stroke()
                lines: List[Tuple[Optional[str], str]] = [(None, f"az {azk:g}°")]
                for i, cv in enumerate(spec.curves):
                    color = series[i % len(series)]
                    x, y = pt(azk, radius(cv.db[k]))
                    cr.set_source_rgb(*_rgb(chrome["surface"]))
                    cr.arc(x, y, 5.5, 0, 2 * math.pi)
                    cr.fill()
                    cr.set_source_rgb(*_rgb(color))
                    cr.arc(x, y, 4.0, 0, 2 * math.pi)
                    cr.fill()
                    lines.append((color, _fmt_polar_value(cv, azk, cv.db[k])))
                tw = max(cr.text_extents(t).x_advance for _c, t in lines) + 24
                th = 15 * len(lines) + 8
                bx, by = 8.0, 8.0
                cr.set_source_rgb(*_rgb(chrome["surface"]))
                cr.rectangle(bx, by, tw, th)
                cr.fill_preserve()
                cr.set_source_rgb(*_rgb(chrome["axis"]))
                cr.stroke()
                for j, (color, txt) in enumerate(lines):
                    if color:
                        cr.set_source_rgb(*_rgb(color))
                        cr.rectangle(bx + 6, by + 6 + 15 * j, 6, 6)
                        cr.fill()
                    cr.set_source_rgb(*_rgb(chrome["ink"] if color else chrome["ink2"]))
                    cr.move_to(bx + (16 if color else 8), by + 15 + 15 * j - 2)
                    cr.show_text(txt)


def describe_tdfb_blob(blob: TdfbBlob) -> str:
    """Multi-line text summary of a decoded TDFB blob."""
    az = [a.azimuth for a in blob.angles]
    el = sorted({a.elevation for a in blob.angles})
    if len(az) > 3:
        step = az[1] - az[0]
        regular = all(az[i + 1] - az[i] == step for i in range(len(az) - 1))
        az_s = f"{az[0]}..{az[-1]} step {step}" if regular else " ".join(str(a) for a in az)
    else:
        az_s = " ".join(str(a) for a in az)
    taps = sorted({len(f) for f in blob.filters[:blob.num_filters * blob.num_angles]})
    mics = "  ".join(f"({x * 1000:.1f}, {y * 1000:.1f}, {z * 1000:.1f})" for x, y, z in blob.mics)
    return "\n".join([
        f"TDFB: {blob.size} bytes, {blob.num_filters} filters, {blob.num_output_channels} output channels, "
        f"{blob.num_output_streams} streams{', beam off defined' if blob.beam_off_defined else ''}"
        f"{', DOA tracking' if blob.track_doa else ''}",
        f"steer angles ({blob.num_angles}): az {az_s}, el {' '.join(str(e) for e in el)}; "
        f"enum angle = value x {blob.angle_enum_mult} + {blob.angle_enum_offs}",
        f"FIR taps {'/'.join(str(t) for t in taps)}; input ch {list(blob.input_channel_select)}, "
        f"output mix {['0x%x' % m for m in blob.output_channel_mix]}",
        f"mics (mm): {mics or 'not defined'}",
    ])


def describe_blob(blob: SofBlob, fs: int = 48000) -> str:
    """Multi-line text summary of a decoded EQ, DRC, MBDRC or TDFB blob."""
    if isinstance(blob, TdfbBlob):
        return describe_tdfb_blob(blob)
    if isinstance(blob, MbdrcBlob):
        return describe_mbdrc_blob(blob, fs)
    if isinstance(blob, DrcBlob):
        return describe_drc_blob(blob, fs)
    return describe_eq_blob(blob)


def plot_spec_for(blob: SofBlob, fs: int) -> PlotSpec:
    """Plot setup for a decoded EQ, DRC or MBDRC blob (for MBDRC the crossover,
    the band DRCs are in ``mbdrc_drc_spec()``)."""
    if isinstance(blob, DrcBlob):
        return drc_plot_spec(blob)
    if isinstance(blob, MbdrcBlob):
        return mbdrc_crossover_spec(blob, fs)
    return eq_plot_spec(blob, fs)


class BlobPlotWindow(Gtk.Window):
    """Top-level window showing a decoded EQ, DRC, MBDRC or TDFB blob and its plot."""

    def __init__(self, parent: Optional[Gtk.Window], title: str, blob: SofBlob, fs: int = 48000) -> None:
        super().__init__(title=title)
        if parent is not None:
            self.set_transient_for(parent)
        # A multiband DRC shows two plots: the crossover and the band DRCs
        self.set_default_size(760, 900 if isinstance(blob, MbdrcBlob) else 560)
        self.blob = blob
        self.fs = fs

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(8)
        box.set_margin_bottom(8)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.info_lbl = info = Gtk.Label(label="", xalign=0.0)
        info.set_selectable(True)
        # Keep the text selectable with the mouse but do not let the label
        # take the focus: a focused selectable label gets all its text
        # selected, drawn in the theme selection colors that are hard to
        # read.
        info.set_focusable(False)
        info.set_hexpand(True)
        top.append(info)
        top.append(Gtk.Label(label="Sample rate:"))
        self.rate_combo = Gtk.ComboBoxText()
        rates = list(RATES) if fs in RATES else sorted(set(RATES) | {fs})
        for r in rates:
            self.rate_combo.append(str(r), f"{r / 1000:g} kHz")
        self.rate_combo.set_active_id(str(fs))
        self.rate_combo.set_valign(Gtk.Align.START)
        self.rate_combo.connect("changed", self._on_rate_changed)
        top.append(self.rate_combo)
        box.append(top)

        # Live reload row, shown only when a blob reader is attached
        self.live_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.live_chk = Gtk.CheckButton(label="Follow control")
        self.live_chk.set_tooltip_text("Re-read the bytes control periodically and redraw when the blob changes")
        self.live_chk.set_active(True)
        self.live_chk.connect("toggled", self._on_live_toggled)
        self.live_row.append(self.live_chk)
        self.live_status = Gtk.Label(label="", xalign=0.0)
        self.live_status.set_hexpand(True)
        self.live_row.append(self.live_status)
        self.live_row.set_visible(False)
        box.append(self.live_row)

        # TDFB beam selection and mic spacing rows, shown only for TDFB blobs
        self.tdfb_row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        beam_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        spacing_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.tdfb_row.append(beam_row)
        self.tdfb_row.append(spacing_row)
        beam_row.append(Gtk.Label(label="Beam:"))
        self.angle_combo = Gtk.ComboBoxText()
        self.angle_combo.set_tooltip_text("Steer angle filter set, as selected by the angle enum control")
        self.angle_combo.connect("changed", self._on_tdfb_angle_changed)
        beam_row.append(self.angle_combo)
        beam_row.append(Gtk.Label(label="Show:"))
        self.view_combo = Gtk.ComboBoxText()
        self.view_combo.connect("changed", self._on_tdfb_view_changed)
        beam_row.append(self.view_combo)
        spacing_row.append(Gtk.Label(label="Mic spacing (mm):"))
        self.spacing_entry = Gtk.Entry()
        self.spacing_entry.set_width_chars(6)
        self.spacing_entry.set_tooltip_text(
            "Distance of the closest microphone pair, by default the blob design value. "
            "Enter the spacing of the device microphones to scale the geometry to it; "
            "clear the field to return to the blob value.")
        self.spacing_entry.connect("activate", lambda _e: self._on_spacing_changed())
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda _c: self._on_spacing_changed())
        self.spacing_entry.add_controller(focus)
        spacing_row.append(self.spacing_entry)
        self.spacing_lbl = Gtk.Label(label="", xalign=0.0)
        spacing_row.append(self.spacing_lbl)
        spacing_row.append(Gtk.Label(label="  Input channels:"))
        self.inch_spin = Gtk.SpinButton.new_with_range(1, 32, 1)
        self.inch_spin.set_tooltip_text(
            "Channel count of the stream into the TDFB, not stored in the blob. By default the "
            "microphones the filters use. With the beam off the firmware copies input channel N "
            "to output channel N when the input and output channel counts are equal, otherwise "
            "it routes the microphones with the output channel mix.")
        self.inch_spin.connect("value-changed", self._on_input_channels_changed)
        spacing_row.append(self.inch_spin)
        # None: the input channels used by the filters
        self._input_channels: Optional[int] = None
        # None: use the blob microphone locations as such
        self._mic_spacing_mm: Optional[float] = None
        self.tdfb_row.set_visible(False)
        box.append(self.tdfb_row)
        self._tdfb_filling = False
        self._tdfb_angle: Optional[int] = None    # None = beam off
        self._tdfb_angle_set = False
        self._tdfb_angle_sig: Optional[Tuple] = None

        self.plot = BlobPlot()
        box.append(self.plot)
        self.plot2 = BlobPlot()
        self.plot2.set_visible(False)
        box.append(self.plot2)
        self.polar = PolarPlot()
        self.polar.set_visible(False)
        box.append(self.polar)
        self.set_child(box)
        self._update()

        self._reader: Optional[Callable[[], Tuple[bool, str]]] = None
        self._name_hint = ""
        self._last_data: Optional[bytes] = None      # the shown blob
        self._bad_data: Optional[bytes] = None       # last undecodable read
        self._bad_status = ""
        self._interval_ms = 1000
        self._timer_id = 0
        self._busy = False
        self._closed = False
        self._state_reader: Optional[Callable[[], Tuple[Optional[int], Optional[bool]]]] = None
        self._last_state: Optional[Tuple[Optional[int], Optional[bool]]] = None
        self._tdfb_on_angle: Optional[int] = None    # beam before switch off
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", lambda _w: self._on_close_request(self))

    def _on_rate_changed(self, combo: Gtk.ComboBoxText) -> None:
        rid = combo.get_active_id()
        if rid:
            self.fs = int(rid)
            self._update()

    def _update(self) -> None:
        self.info_lbl.set_text(describe_blob(self.blob, self.fs))
        is_tdfb = isinstance(self.blob, TdfbBlob)
        is_mbdrc = isinstance(self.blob, MbdrcBlob)
        self.tdfb_row.set_visible(is_tdfb)
        self.plot.set_visible(not is_tdfb)
        self.plot2.set_visible(is_mbdrc)
        if is_mbdrc:
            self.plot2.set_spec(mbdrc_drc_spec(self.blob))
        self.polar.set_visible(is_tdfb)
        if is_tdfb:
            self._fill_tdfb_angles()
            self._fill_input_channels()
            self._fill_tdfb_views()
            self._update_polar()
        else:
            self.plot.set_spec(plot_spec_for(self.blob, self.fs))

    # TDFB beam and view selection -------------------------------------
    def _fill_tdfb_angles(self) -> None:
        blob = self.blob
        sig = (tuple((a.azimuth, a.elevation) for a in blob.angles),
               blob.angle_enum_mult, blob.angle_enum_offs)
        if sig == self._tdfb_angle_sig:
            return
        self._tdfb_angle_sig = sig
        if (not self._tdfb_angle_set
                or self._tdfb_angle is not None and self._tdfb_angle >= len(blob.angles)):
            # Default to the beam closest to the front
            self._tdfb_angle = min(range(len(blob.angles)), key=lambda i: abs(blob.angles[i].azimuth))
            self._tdfb_angle_set = True
        self._tdfb_filling = True
        self.angle_combo.remove_all()
        for i in range(len(blob.angles)):
            self.angle_combo.append(f"a{i}", tdfb_angle_label(blob, i))
        # Beam off is a pass-through also without a beam-off set in the blob
        self.angle_combo.append("off", tdfb_angle_label(blob, None))
        self.angle_combo.set_active_id("off" if self._tdfb_angle is None else f"a{self._tdfb_angle}")
        self._tdfb_filling = False

    def _fill_tdfb_views(self) -> None:
        prev = self.view_combo.get_active_id()
        views = tdfb_views(self._plot_tdfb_blob(), self._tdfb_angle, self.fs)
        self._tdfb_filling = True
        self.view_combo.remove_all()
        for vid, lbl in views:
            self.view_combo.append(vid, lbl)
        ids = [v[0] for v in views]
        if ids:
            self.view_combo.set_active_id(prev if prev in ids else ids[0])
        self._tdfb_filling = False

    def _plot_tdfb_blob(self) -> TdfbBlob:
        """The blob with the microphone spacing and the input channel count
        from the window applied."""
        blob = self.blob
        if self._input_channels is not None:
            blob = replace(blob, input_channels=max(self._input_channels, blob.used_input_channels()))
        if self._mic_spacing_mm is None:
            return blob
        return with_mic_spacing(blob, self._mic_spacing_mm / 1000.0)

    def _fill_input_channels(self) -> None:
        used = self.blob.used_input_channels()
        self._tdfb_filling = True
        # The firmware rejects a stream with fewer channels than the filters use
        self.inch_spin.set_range(used, max(32, used))
        self.inch_spin.set_value(max(self._input_channels or used, used))
        self._tdfb_filling = False

    def _on_input_channels_changed(self, spin: Gtk.SpinButton) -> None:
        if self._tdfb_filling or not isinstance(self.blob, TdfbBlob):
            return
        n = spin.get_value_as_int()
        self._input_channels = None if n == self.blob.used_input_channels() else n
        self._fill_tdfb_views()
        self._update_polar()

    def _blob_spacing_text(self) -> str:
        d0 = mic_spacing(self.blob)
        return "" if d0 is None else f"{d0 * 1000:.1f}"

    def _update_polar(self) -> None:
        view = self.view_combo.get_active_id() or "g0"
        blob_txt = self._blob_spacing_text()
        if self._mic_spacing_mm is None:
            # Follow the blob design value until the user enters another one
            self.spacing_entry.set_text(blob_txt)
            self.spacing_entry.remove_css_class("error")
            self.spacing_lbl.set_text("blob design" if blob_txt else "no mic locations in blob")
        else:
            self.spacing_lbl.set_text(f"blob design {blob_txt} mm" if blob_txt else "no mic locations in blob")
        self.polar.set_spec(tdfb_polar_spec(self._plot_tdfb_blob(), self._tdfb_angle, view, self.fs))

    def _on_spacing_changed(self) -> None:
        txt = self.spacing_entry.get_text().strip().replace(",", ".")
        if not txt or (self._mic_spacing_mm is None and txt == self._blob_spacing_text()):
            value: Optional[float] = None
        else:
            try:
                value = float(txt)
            except ValueError:
                value = -1.0
            if not 0.0 < value <= 1000.0:
                self.spacing_entry.add_css_class("error")
                return
        self.spacing_entry.remove_css_class("error")
        if value != self._mic_spacing_mm or not txt:
            self._mic_spacing_mm = value
            if isinstance(self.blob, TdfbBlob):
                self._update_polar()

    def _on_tdfb_angle_changed(self, combo: Gtk.ComboBoxText) -> None:
        if self._tdfb_filling:
            return
        aid = combo.get_active_id()
        if not aid:
            return
        self._tdfb_angle = None if aid == "off" else int(aid[1:])
        self._fill_tdfb_views()
        self._update_polar()

    def _on_tdfb_view_changed(self, _combo: Gtk.ComboBoxText) -> None:
        if not self._tdfb_filling:
            self._update_polar()

    def select_tdfb_beam(self, angle_index: Optional[int]) -> None:
        """Select a steer angle (None = beam off) like the TDFB controls do."""
        if not isinstance(self.blob, TdfbBlob):
            return
        if angle_index == self._tdfb_angle:
            return
        self._tdfb_angle = angle_index
        self.angle_combo.set_active_id("off" if angle_index is None else f"a{angle_index}")

    def set_blob(self, blob: SofBlob) -> None:
        """Replace the shown blob and redraw the header text and plot."""
        self.blob = blob
        self._update()

    def follow_source(
        self,
        reader: Callable[[], Tuple[bool, str]],
        data: bytes,
        name_hint: str,
        interval_ms: int = 1000,
    ) -> None:
        """Poll ``reader`` and redraw when the blob content changes.

        ``reader`` runs in a worker thread and returns ``(ok, text)`` like
        ``read_kcontrol_blob()``; ``data`` is the content already shown.
        Bytes kcontrol writes do not raise ALSA control events, so the
        control is polled while the window is open.
        """
        self._reader = reader
        self._last_data = data
        self._name_hint = name_hint
        self._interval_ms = max(200, interval_ms)
        self.live_row.set_visible(True)
        self._set_status("following, no change yet")
        self._start_timer()

    def follow_tdfb_controls(
        self,
        state_reader: Callable[[], Tuple[Optional[int], Optional[bool]]],
        state: Tuple[Optional[int], Optional[bool]],
    ) -> None:
        """Follow the TDFB angle enum and beam switch controls.

        ``state_reader`` runs in the poll worker thread and returns
        ``(angle_enum_value, beam_on)``, either may be None if the control
        does not exist. The beam is re-selected only when the controls
        change, so a beam picked by hand in the window stays until then.
        """
        self._state_reader = state_reader
        self._apply_tdfb_state(state)

    def _apply_tdfb_state(self, state: Tuple[Optional[int], Optional[bool]]) -> None:
        if self._last_state is not None:
            # A failed read is None like a missing control: keep the last
            # value read, a missing control stays None anyway
            state = tuple(new if new is not None else old
                          for new, old in zip(state, self._last_state))
        if state == self._last_state or not isinstance(self.blob, TdfbBlob):
            return
        self._last_state = state
        enum_val, beam_on = state
        blob = self.blob
        if beam_on is False:
            if self._tdfb_angle is not None:
                self._tdfb_on_angle = self._tdfb_angle
            self.select_tdfb_beam(None)
        elif enum_val is not None:
            self.select_tdfb_beam(blob.angle_for_enum(enum_val))
        elif beam_on and self._tdfb_angle is None:
            # No angle enum value: switch on restores the beam shown before off
            on = self._tdfb_on_angle
            if on is None or on >= len(blob.angles):
                on = min(range(len(blob.angles)), key=lambda i: abs(blob.angles[i].azimuth))
            self.select_tdfb_beam(on)

    def _set_status(self, msg: str) -> None:
        self.live_status.set_text(msg)

    def _start_timer(self) -> None:
        if not self._timer_id and self._reader and not self._closed:
            self._timer_id = GLib.timeout_add(self._interval_ms, self._on_poll)

    def _stop_timer(self) -> None:
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0

    def _on_live_toggled(self, chk: Gtk.CheckButton) -> None:
        if chk.get_active():
            self._set_status("following")
            self._start_timer()
        else:
            self._stop_timer()
            self._set_status("paused")

    def _on_close_request(self, _w: Gtk.Window) -> bool:
        self._closed = True
        self._stop_timer()
        return False

    def _on_poll(self) -> bool:
        if self._closed or not self._reader:
            self._timer_id = 0
            return False
        if self._busy:
            return True
        self._busy = True
        reader = self._reader
        state_reader = self._state_reader

        def worker() -> None:
            ok, txt = reader()
            state = state_reader() if state_reader else None
            GLib.idle_add(self._on_poll_result, ok, txt, state)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _on_poll_result(self, ok: bool, txt: str, state: Optional[Tuple] = None) -> bool:
        self._busy = False
        if self._closed or not self.live_chk.get_active():
            # Closed, or paused while the read was in flight: keep the plot
            return False
        if state is not None:
            self._apply_tdfb_state(state)
        if not ok:
            self._set_status(f"read failed: {txt}")
            return False
        data = txt.encode("ascii", errors="replace")
        if data == self._last_data:
            self._bad_data = None
            status = self.live_status.get_text()
            if status.startswith("read failed"):
                # The polling recovered, the shown blob is still current
                self._set_status("following, no change since the read failure")
            elif status.startswith("new blob not decodable"):
                self._set_status("following, the control has the shown blob again")
            return False
        if data == self._bad_data:
            # Still the undecodable blob, the shown one is not current
            self._set_status(self._bad_status)
            return False
        try:
            blob = decode_sof_blob(data, self._name_hint)
        except (EqBlobError, ValueError) as exc:
            self._bad_data = data
            self._bad_status = f"new blob not decodable: {exc}"
            self._set_status(self._bad_status)
            return False
        self._bad_data = None
        self._last_data = data
        self.set_blob(blob)
        self._set_status("updated " + time.strftime("%H:%M:%S"))
        return False
