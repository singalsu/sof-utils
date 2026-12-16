# SPDX-License-Identifier: BSD-3-Clause
"""GTK4 window that plots decoded SOF EQ IIR / FIR blob channel responses."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence, Tuple

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from .eq_blob import (  # noqa: E402
    EQ_KIND_FIR,
    EqBlob,
    EqBlobError,
    channel_magnitudes_db,
    decode_eq_blob,
    log_freqs,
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
    """One plotted magnitude curve with its legend label."""
    label: str
    db: List[float]
    channels: str = ""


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


def _nice_step(span: float) -> float:
    for s in (1, 2, 3, 5, 10, 20, 30, 50, 100):
        if span / s <= 8:
            return float(s)
    return 200.0


class EqResponsePlot(Gtk.DrawingArea):
    """Magnitude response plot on a log frequency axis with hover readout."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_width(640)
        self.set_content_height(360)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.freqs: List[float] = []
        self.curves: List[PlotCurve] = []
        self._hover_x: Optional[float] = None
        self._plot_rect = (0.0, 0.0, 1.0, 1.0)
        self.set_draw_func(self._on_draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    def set_curves(self, freqs: List[float], curves: List[PlotCurve]) -> None:
        self.freqs = freqs
        self.curves = curves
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

    def _y_range(self) -> Tuple[float, float]:
        vals = [v for cv in self.curves for v in cv.db if v > SILENT_DB]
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
        if not self.freqs or not self.curves:
            return

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(11)
        legend_h = 16 * len(self.curves) + 6
        x0, y0 = 62.0, 12.0
        x1, y1 = width - 14.0, height - 44.0 - legend_h
        if x1 - x0 < 50 or y1 - y0 < 40:
            return
        self._plot_rect = (x0, y0, x1, y1)
        f_lo, f_hi = self.freqs[0], self.freqs[-1]
        l_lo, l_hi = math.log10(f_lo), math.log10(f_hi)
        d_lo, d_hi = self._y_range()

        def fx(f: float) -> float:
            return x0 + (math.log10(f) - l_lo) / (l_hi - l_lo) * (x1 - x0)

        def dy(d: float) -> float:
            d = min(max(d, d_lo), d_hi)
            return y1 - (d - d_lo) / (d_hi - d_lo) * (y1 - y0)

        # Grid and tick labels
        cr.set_line_width(1.0)
        step = _nice_step(d_hi - d_lo)
        d = d_lo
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
        decade = 10 ** math.floor(l_lo)
        while decade <= f_hi:
            for m in (1, 2, 5):
                f = decade * m
                if f < f_lo or f > f_hi:
                    continue
                x = round(fx(f)) + 0.5
                cr.set_source_rgb(*_rgb(chrome["grid"]))
                cr.move_to(x, y0)
                cr.line_to(x, y1)
                cr.stroke()
                lbl = f"{f / 1000:g}k" if f >= 1000 else f"{f:g}"
                ext = cr.text_extents(lbl)
                cr.set_source_rgb(*_rgb(chrome["ink2"]))
                cr.move_to(x - ext.x_advance / 2, y1 + 15)
                cr.show_text(lbl)
            decade *= 10
        cr.set_source_rgb(*_rgb(chrome["axis"]))
        cr.rectangle(x0 + 0.5, y0 + 0.5, x1 - x0 - 1, y1 - y0 - 1)
        cr.stroke()
        cr.set_source_rgb(*_rgb(chrome["ink2"]))
        title = "Frequency (Hz)"
        ext = cr.text_extents(title)
        cr.move_to((x0 + x1 - ext.x_advance) / 2, y1 + 31)
        cr.show_text(title)
        title = "Magnitude (dB)"
        ext = cr.text_extents(title)
        cr.save()
        cr.move_to(16, (y0 + y1 + ext.x_advance) / 2)
        cr.rotate(-math.pi / 2)
        cr.show_text(title)
        cr.restore()

        # Curves (2 px lines, fixed slot order)
        cr.save()
        cr.rectangle(x0, y0, x1 - x0, y1 - y0)
        cr.clip()
        cr.set_line_width(2.0)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for i, cv in enumerate(self.curves):
            cr.set_source_rgb(*_rgb(series[i % len(series)]))
            for k, (f, v) in enumerate(zip(self.freqs, cv.db)):
                if k == 0:
                    cr.move_to(fx(f), dy(v))
                else:
                    cr.line_to(fx(f), dy(v))
            cr.stroke()
        cr.restore()

        # Legend: colored swatch + label in text ink
        ly = y1 + 52
        for i, cv in enumerate(self.curves):
            cr.set_source_rgb(*_rgb(series[i % len(series)]))
            cr.set_line_width(2.0)
            cr.move_to(x0, ly + i * 16 - 4)
            cr.line_to(x0 + 18, ly + i * 16 - 4)
            cr.stroke()
            cr.set_source_rgb(*_rgb(chrome["ink"]))
            cr.move_to(x0 + 24, ly + i * 16)
            cr.show_text(cv.label)

        # Hover crosshair and readout
        if self._hover_x is not None and x0 <= self._hover_x <= x1:
            lf = l_lo + (self._hover_x - x0) / (x1 - x0) * (l_hi - l_lo)
            f_h = 10 ** lf
            k = min(range(len(self.freqs)), key=lambda j: abs(self.freqs[j] - f_h))
            xh = round(fx(self.freqs[k])) + 0.5
            cr.set_source_rgb(*_rgb(chrome["axis"]))
            cr.set_line_width(1.0)
            cr.move_to(xh, y0)
            cr.line_to(xh, y1)
            cr.stroke()
            lines = [f"{self.freqs[k]:.0f} Hz"]
            for i, cv in enumerate(self.curves):
                v = cv.db[k]
                cr.set_source_rgb(*_rgb(chrome["surface"]))
                cr.arc(xh, dy(v), 5.5, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgb(*_rgb(series[i % len(series)]))
                cr.arc(xh, dy(v), 4.0, 0, 2 * math.pi)
                cr.fill()
                lines.append(f"ch {cv.channels}: {v:+.2f} dB")
            tw = max(cr.text_extents(t).x_advance for t in lines) + 16
            th = 15 * len(lines) + 8
            bx = xh + 10 if xh + 10 + tw < x1 else xh - 10 - tw
            by = y0 + 6
            cr.set_source_rgb(*_rgb(chrome["surface"]))
            cr.rectangle(bx, by, tw, th)
            cr.fill_preserve()
            cr.set_source_rgb(*_rgb(chrome["axis"]))
            cr.stroke()
            for j, t in enumerate(lines):
                if j > 0:
                    cr.set_source_rgb(*_rgb(series[(j - 1) % len(series)]))
                    cr.rectangle(bx + 6, by + 6 + 15 * j, 6, 6)
                    cr.fill()
                cr.set_source_rgb(*_rgb(chrome["ink"] if j else chrome["ink2"]))
                cr.move_to(bx + (16 if j else 8), by + 15 + 15 * j - 2)
                cr.show_text(t)


def describe_blob(blob: EqBlob) -> str:
    """Multi-line text summary of a decoded blob (header, assignment, responses)."""
    kind = "EQ FIR" if blob.kind == EQ_KIND_FIR else "EQ IIR"
    out = [
        f"{kind}: {blob.size} bytes, {blob.channels_in_config} channels, "
        f"{len(blob.responses)} responses",
        "assign_response: " + " ".join(str(a) for a in blob.assign_response),
    ]
    for r in blob.responses:
        out.append(f"  resp {r.index}: {r.describe(blob.kind)}")
    return "\n".join(out)


class EqBlobWindow(Gtk.Window):
    """Top-level window showing a decoded EQ blob and its channel responses."""

    def __init__(self, parent: Optional[Gtk.Window], title: str, blob: EqBlob, fs: int = 48000) -> None:
        super().__init__(title=title)
        if parent is not None:
            self.set_transient_for(parent)
        self.set_default_size(760, 560)
        self.blob = blob
        self.fs = fs

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(8)
        box.set_margin_bottom(8)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.info_lbl = info = Gtk.Label(label=describe_blob(blob), xalign=0.0)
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

        self.plot = EqResponsePlot()
        box.append(self.plot)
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
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", lambda _w: self._on_close_request(self))

    def _on_rate_changed(self, combo: Gtk.ComboBoxText) -> None:
        rid = combo.get_active_id()
        if rid:
            self.fs = int(rid)
            self._update()

    def _update(self) -> None:
        freqs = log_freqs(self.fs, n=400)
        self.plot.set_curves(freqs, group_channel_curves(self.blob, freqs, self.fs))

    def set_blob(self, blob: EqBlob) -> None:
        """Replace the shown blob and redraw the header text and curves."""
        self.blob = blob
        self.info_lbl.set_text(describe_blob(blob))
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

        def worker() -> None:
            ok, txt = reader()
            GLib.idle_add(self._on_poll_result, ok, txt)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _on_poll_result(self, ok: bool, txt: str) -> bool:
        self._busy = False
        if self._closed or not self.live_chk.get_active():
            # Closed, or paused while the read was in flight: keep the plot
            return False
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
            blob = decode_eq_blob(data, self._name_hint)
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
