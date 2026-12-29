# SPDX-License-Identifier: BSD-3-Clause
"""GTK4 user interface of sof-eq in the sof-ucm style.

The header bar selects the target (local or SSH) and runs the device
detection, the measurement, the design and the export. The left panel has
the device names, the measurement settings, the measurements to average
and the design options. The center shows the plots and the log, the right
panel the design summary and the live EQ controls for listening tests.
Long operations run in worker threads that report back to the GTK main
loop with GLib.idle_add().
"""

from __future__ import annotations

import os
import re
import threading
import traceback
from typing import Callable, Dict, List, Optional

import gi
import numpy as np

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk  # noqa: E402

from . import devices, measure, mls, prep  # noqa: E402
from .design_data import measurement_settings  # noqa: E402
from .generate import (DEFAULT_CREST, DesignResult, FirOptions, clip_summary,  # noqa: E402
                       auto_bass, auto_correct_up_to, auto_lowpass, describe_built_in_mic,
                       describe_lowpass, design_blobs,
                       export_ucm_tarball, load_measurement, smoothed_measurement)
from .levy_sm import LevySmOptions  # noqa: E402
from .parametric import peq_name  # noqa: E402
from .gui_drc import DrcPage  # noqa: E402
from .plot import (HeatmapSpec, PlotSpec, design_specs, draw_heatmap,  # noqa: E402
                   draw_plot, measured_spec, measurement_spec, save_png)
from .target import Target, TargetError  # noqa: E402
from .theme import apply_dark_theme  # noqa: E402
from .ucm_conf import (UCM_BLOB_ROOT, tarball_install_hint, validate_endpoint,  # noqa: E402
                       validate_dmi_field)

APP_ID = "org.thesofproject.SofEq"

APP_CSS = """
window {
    background-color: #131313;
    color: #e7e7e7;
}
.heading {
    font-weight: bold;
    color: #93c5fd;
}
.high-level-panel {
    border: 2px solid #535353;
    border-radius: 6px;
    background-color: #181818;
}
.high-level-panel > border {
    border: none;
}
.sub-panel-frame, frame {
    border: 1px solid #3f3f3f;
    border-radius: 4px;
}
frame > border {
    border: none;
}
paned > separator {
    background-color: #3f3f3f;
    min-width: 5px;
    min-height: 5px;
}
paned > separator:hover {
    background-color: #60a5fa;
}
textview {
    background-color: #121212;
    color: #d4d4d4;
    font-size: 11px;
}
.warning-text {
    color: #fbbf24;
}
"""

MIN_FIR_LENGTH = 15        # the shortest FIR of the design, 0 is no FIR
REC_FORMATS = ["S16_LE", "S32_LE", "S24_LE", "S24_3LE"]
PLOT_TABS = [("measurement", "Measurement"), ("measured", "Design input"), ("target_vs_achieved", "Target vs. achieved"),
             ("equalized", "Equalized"), ("difference", "Difference")]


DMI_VENDOR_HINT = "DMI sys_vendor"
DMI_PRODUCT_HINT = "DMI product_name"

class PlotArea(Gtk.DrawingArea):
    """Frequency response plot with a hover readout."""

    def __init__(self, empty: str = "No data yet: measure, or add measurement files") -> None:
        super().__init__()
        self.spec = None    # a PlotSpec or a HeatmapSpec
        self.empty = empty
        self._hover_x: Optional[float] = None
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_content_width(280)
        self.set_content_height(320)
        self.set_draw_func(self._on_draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

    def set_spec(self, spec) -> None:
        """Show ``spec``, None for an empty plot."""
        self.spec = spec
        self.queue_draw()

    def _on_motion(self, _c, x: float, _y: float) -> None:
        self._hover_x = x
        self.queue_draw()

    def _on_leave(self, _c) -> None:
        self._hover_x = None
        self.queue_draw()

    def _on_draw(self, _area, cr, width: int, height: int) -> None:
        if isinstance(self.spec, HeatmapSpec):
            draw_heatmap(cr, width, height, self.spec, dark=True)
            return
        draw_plot(cr, width, height, self.spec, dark=True, hover_x=self._hover_x)
        if self.spec is None:
            cr.set_source_rgb(0.6, 0.6, 0.6)
            cr.set_font_size(13)
            msg = self.empty
            ext = cr.text_extents(msg)
            cr.move_to((width - ext.x_advance) / 2, height / 2)
            cr.show_text(msg)


def _heading(text: str) -> Gtk.Label:
    lbl = Gtk.Label(label=text, xalign=0)
    lbl.add_css_class("heading")
    lbl.set_margin_top(10)
    return lbl


def _spin(lo: float, hi: float, step: float, value: float, digits: int = 0) -> Gtk.SpinButton:
    sb = Gtk.SpinButton.new_with_range(lo, hi, step)
    sb.set_digits(digits)
    sb.set_value(value)
    return sb


def _clip_rows(c) -> List[str]:
    """Return short aligned rows of the clip test peak levels, so that the
    narrow summary pane does not wrap them."""
    rows = []
    for pt, pk in zip(c.points, c.peak_db):
        m = re.match(r"IIR section (\d+) after gain (\S+) shift (\S+)$", pt)
        if m:
            rows.append(f"{'IIR ' + m.group(1) + ' scaled':<17s}{pk:+6.1f} dBFS")
            rows.append(f"{'  gain, shift':<17s}{float(m.group(2)):6.3f}, {m.group(3)}")
            continue
        label = pt.replace(" output", "")
        label = re.sub(r"IIR sum of parallel branches (\d+) - (\d+)", r"IIR branches \1-\2",
                       label)
        rows.append(f"{label:<17s}{pk:+6.1f} dBFS")
    return rows


class SofEqWindow(DrcPage, Gtk.ApplicationWindow):
    """Main window of sof-eq."""

    def __init__(self, app: Gtk.Application, ssh: Optional[str] = None,
                 data_dir: str = "sof_eq_data", meas_files: Optional[List[str]] = None) -> None:
        super().__init__(application=app, title="SOF EQ")
        self.set_default_size(1500, 900)
        self.detection: Optional[devices.Detection] = None
        # The measurement file whose DMI names are in the vendor and product
        # entries, they are then not replaced by the detected target's
        self._dmi_meas: Optional[str] = None
        self._export_dir: Optional[str] = None     # the last export folder, it has names
        # Drop-down entries before the PCMs, a "select" prompt
        self._dd_offset: Dict[Gtk.DropDown, int] = {}
        self.design: Optional[DesignResult] = None
        self._design_opts = None    # _design_options() of the design
        self.meas_rows: List[tuple] = []
        self.busy = False
        self._updating_devices = False
        self._mic_probe_pending = False
        self._drc_card: Optional[int] = None    # card of the shown DRC state
        self._drc_read_pending = False
        self._init_drc()
        self._build_header(ssh)
        self._build_body(data_dir)
        self._on_page()
        for fn in meas_files or []:
            self.add_measurement(fn, checked=True)
        self._update_buttons()

    # ------------------------------------------------------------------ UI

    def _build_header(self, ssh: Optional[str]) -> None:
        hbar = Gtk.HeaderBar()
        self.set_titlebar(hbar)
        hbar.pack_start(Gtk.Label(label="Target:"))
        self.ssh_entry = Gtk.Entry(placeholder_text="local, or user@host for SSH")
        self.ssh_entry.set_width_chars(22)
        if ssh:
            self.ssh_entry.set_text(ssh)
        self.ssh_entry.connect("changed", lambda _e: self._on_target_changed())
        hbar.pack_start(self.ssh_entry)
        self.detect_btn = Gtk.Button(label="Detect")
        self.detect_btn.set_tooltip_text("List the PCMs, pick the speaker and the microphone and "
                                         "read the DMI names of the target")
        self.detect_btn.connect("clicked", lambda _b: self.on_detect())
        hbar.pack_start(self.detect_btn)
        self.measure_btn = Gtk.Button(label="Measure")
        self.measure_btn.add_css_class("suggested-action")
        self.measure_btn.connect("clicked", lambda _b: self.on_measure_thd() if self.drc_mode()
                                 else self.on_measure())
        hbar.pack_start(self.measure_btn)
        self.design_btn = Gtk.Button(label="Design EQ")
        self.design_btn.connect("clicked", lambda _b: self.on_propose() if self.drc_mode()
                                else self.on_design())
        hbar.pack_start(self.design_btn)
        self.spinner = Gtk.Spinner()
        hbar.pack_end(self.spinner)
        self.export_btn = Gtk.Button(label="Export UCM…")
        self.export_btn.connect("clicked", lambda _b: self.on_export_drc() if self.drc_mode()
                                else self.on_export())
        hbar.pack_end(self.export_btn)
        # The EQ and DRC pages: the settings, the plots and the summary
        self.page_stack = Gtk.Stack()
        self.page_switcher = Gtk.StackSwitcher(stack=self.page_stack)
        hbar.set_title_widget(self.page_switcher)

    def _build_body(self, data_dir: str) -> None:
        outer = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.set_child(outer)
        left = Gtk.Frame()
        left.add_css_class("high-level-panel")
        left.set_child(self._build_left(data_dir))
        outer.set_start_child(left)
        outer.set_resize_start_child(False)
        outer.set_shrink_start_child(False)
        inner = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        outer.set_end_child(inner)
        center = Gtk.Frame()
        center.add_css_class("high-level-panel")
        center.set_child(self._build_center())
        inner.set_start_child(center)
        inner.set_resize_start_child(True)
        # Never squeeze a pane below its minimum width: GTK4 would clip it
        inner.set_shrink_start_child(False)
        right = Gtk.Frame()
        right.add_css_class("high-level-panel")
        right.set_child(self._build_right())
        inner.set_end_child(right)
        inner.set_resize_end_child(False)
        inner.set_shrink_end_child(False)
        outer.set_position(360)
        inner.set_position(770)

    def _grid_row(self, grid: Gtk.Grid, row: int, label: str, widget: Gtk.Widget) -> int:
        grid.attach(Gtk.Label(label=label, xalign=0), 0, row, 1, 1)
        widget.set_hexpand(True)
        grid.attach(widget, 1, row, 1, 1)
        return row + 1

    def _page_grid(self) -> Gtk.Grid:
        grid = Gtk.Grid(column_spacing=8, row_spacing=4)
        for m in ("start", "end"):
            getattr(grid, f"set_margin_{m}")(10)
        return grid

    def _build_left(self, data_dir: str) -> Gtk.Widget:
        grid = Gtk.Grid(column_spacing=8, row_spacing=4)
        for m in ("start", "end", "top"):
            getattr(grid, f"set_margin_{m}")(10)
        r = 0
        grid.attach(_heading("Device"), 0, r, 2, 1)
        r += 1
        self.vendor_entry = Gtk.Entry(placeholder_text=DMI_VENDOR_HINT)
        r = self._grid_row(grid, r, "Vendor", self.vendor_entry)
        self.product_entry = Gtk.Entry(placeholder_text=DMI_PRODUCT_HINT)
        r = self._grid_row(grid, r, "Product", self.product_entry)
        self.endpoint_entry = Gtk.Entry(text="speaker")
        r = self._grid_row(grid, r, "Endpoint", self.endpoint_entry)
        self.blobroot_entry = Gtk.Entry(text=UCM_BLOB_ROOT)
        r = self._grid_row(grid, r, "UCM blob root", self.blobroot_entry)

        grid.attach(_heading("Measurement"), 0, r, 2, 1)
        r += 1
        self.speaker_dd = Gtk.DropDown.new_from_strings(["(detect first)"])
        # A speaker picked by hand enables the device buttons
        self.speaker_dd.connect("notify::selected", lambda *_a: self._update_buttons())
        self.speaker_dd.connect("notify::selected", lambda _d, _p: self._on_speaker_selected())
        r = self._grid_row(grid, r, "Speaker", self.speaker_dd)
        self.mic_dd = Gtk.DropDown.new_from_strings(["(detect first)"])
        self.mic_dd.connect("notify::selected", lambda _d, _p: self._on_mic_selected())
        r = self._grid_row(grid, r, "Microphone", self.mic_dd)
        self.spk_ch_spin = _spin(1, 8, 1, 2)
        r = self._grid_row(grid, r, "Speaker channels", self.spk_ch_spin)
        self.mic_ch_spin = _spin(1, 8, 1, 1)
        r = self._grid_row(grid, r, "Mic channels", self.mic_ch_spin)
        self.fmt_dd = Gtk.DropDown.new_from_strings(REC_FORMATS)
        r = self._grid_row(grid, r, "Capture format", self.fmt_dd)
        cal_box = Gtk.Box(spacing=4)
        self.cal_entry = Gtk.Entry(placeholder_text="none")
        self.cal_entry.set_hexpand(True)
        cal_btn = Gtk.Button(label="…")
        cal_btn.connect("clicked", lambda _b: self._choose_file(self.cal_entry.set_text))
        cal_box.append(self.cal_entry)
        cal_box.append(cal_btn)
        r = self._grid_row(grid, r, "Mic calibration", cal_box)
        self.dir_entry = Gtk.Entry(text=data_dir)
        r = self._grid_row(grid, r, "Data directory", self.dir_entry)
        self.prep_check = Gtk.CheckButton(label="Prep: EQs pass-through, DRC/TDFB off", active=True)
        self.prep_check.set_tooltip_text("Program pass-through EQ blobs and switch off the DRC, "
                                         "MBDRC and TDFB beamformer of the speaker and microphone "
                                         "cards before measuring, e.g. for a laptop DMIC as the "
                                         "microphone. Not restored, UCM sets them again when the "
                                         "device is enabled.")
        grid.attach(self.prep_check, 0, r, 2, 1)
        r += 1
        shared = grid

        grid = self._page_grid()
        r = 0
        grid.attach(_heading("Measurements to average"), 0, r, 2, 1)
        r += 1
        self.meas_list = Gtk.ListBox()
        self.meas_list.set_selection_mode(Gtk.SelectionMode.NONE)
        sw = Gtk.ScrolledWindow(min_content_height=110)
        sw.set_child(self.meas_list)
        frame = Gtk.Frame()
        frame.add_css_class("sub-panel-frame")
        frame.set_child(sw)
        grid.attach(frame, 0, r, 2, 1)
        r += 1
        bbox = Gtk.Box(spacing=4)
        add_btn = Gtk.Button(label="Add files…")
        add_btn.connect("clicked", lambda _b: self._choose_meas_files())
        clr_btn = Gtk.Button(label="Clear")
        clr_btn.connect("clicked", lambda _b: self.clear_measurements())
        bbox.append(add_btn)
        bbox.append(clr_btn)
        grid.attach(bbox, 0, r, 2, 1)
        r += 1

        d = LevySmOptions()
        f = FirOptions()
        grid.attach(_heading("Design"), 0, r, 2, 1)
        r += 1
        self.nbq_spin = _spin(0, 7, 1, d.n_bq)
        self.nbq_spin.set_tooltip_text("Biquads fitted to the EQ target after the fixed "
                                       "high-pass, 0 for the high-pass only")
        r = self._grid_row(grid, r, "Fitted IIR biquads", self.nbq_spin)
        self.hp_spin = _spin(20, 1000, 10, d.highpass)
        self.hp_spin.set_tooltip_text("Fixed 2nd order high-pass of the IIR EQ, also the "
                                      "high-pass of the EQ target. Set to two octaves under "
                                      "the bass -3 dB point of the smoothed measurement when "
                                      "the measurements change.")
        r = self._grid_row(grid, r, "High-pass (Hz)", self.hp_spin)
        self.lp_spin = _spin(2000, 20000, 500, d.lowpass)
        self.lp_spin.set_tooltip_text("2nd order low-pass of the EQ target, higher for a flat "
                                      "target up to higher frequencies. Set when the "
                                      "measurements change to 10 kHz, lowered for a speaker "
                                      "that falls fast in the treble so that the target asks "
                                      "for at most the max boost there.")
        r = self._grid_row(grid, r, "Target low-pass (Hz)", self.lp_spin)
        # The target of the design input plot follows the filters
        self.hp_spin.connect("value-changed", self._on_eq_target_changed)
        self.lp_spin.connect("value-changed", self._on_eq_target_changed)
        self.fmin_spin = _spin(50, 1000, 10, d.fmin)
        self.fmin_spin.set_tooltip_text("Start of the IIR fit band, set to an octave under the "
                                        "bass -3 dB point of the smoothed measurement when "
                                        "the measurements change")
        r = self._grid_row(grid, r, "IIR fit from (Hz)", self.fmin_spin)
        self.fmax_spin = _spin(2000, 20000, 100, d.fmax)
        r = self._grid_row(grid, r, "IIR fit to (Hz)", self.fmax_spin)
        self.boost_spin = _spin(0, 24, 1, d.max_boost)
        self.boost_spin.set_tooltip_text("Most EQ boost over the mid band level. A larger "
                                         "boost lowers the EQ level and the loudness more, "
                                         "the speaker does not play much of the boosted bass.")
        r = self._grid_row(grid, r, "Max boost (dB)", self.boost_spin)
        self.headroom_spin = _spin(0, 12, 0.5, 0, digits=1)
        self.headroom_spin.set_tooltip_text("EQ output peak of the IEC 60268-1 programme signal "
                                            "under full scale. The signal is limited to the "
                                            "programme crest factor below.")
        r = self._grid_row(grid, r, "Headroom (dB)", self.headroom_spin)
        self.crest_spin = _spin(1.5, 10, 0.5, DEFAULT_CREST, digits=1)
        self.crest_spin.set_tooltip_text("Crest factor (peak / RMS) of the programme signal "
                                         "that sets the EQ level. 2, as in the SOF Octave "
                                         "tool, is a strict worst case: already the fixed "
                                         "high-pass raises the peaks of so limited a signal "
                                         "by about 5 dB. 3 is closer to loud masters.")
        r = self._grid_row(grid, r, "Programme crest", self.crest_spin)
        self.firlen_spin = _spin(0, 255, 2, f.length)
        self.firlen_spin.set_tooltip_text(f"FIR taps, odd, {MIN_FIR_LENGTH} or more, 0 for no "
                                          "FIR correction, the FIR is then a pass-through")
        self._firlen_prev = f.length
        self.firlen_spin.connect("value-changed", self._on_firlen_changed)
        r = self._grid_row(grid, r, "FIR length", self.firlen_spin)
        self.firmin_spin = _spin(100, 2000, 10, f.fmin)
        r = self._grid_row(grid, r, "FIR band from (Hz)", self.firmin_spin)
        self.firmax_spin = _spin(2000, 20000, 100, f.fmax)
        r = self._grid_row(grid, r, "FIR band to (Hz)", self.firmax_spin)
        self.corr_lo_spin = _spin(20, 10000, 10, 20)
        self.corr_lo_spin.set_tooltip_text("No correction below this frequency, the EQ target "
                                           "is held at its level here. 20 for no limit. Use "
                                           "e.g. to leave the bass uncorrected.")
        self.corr_hi_spin = _spin(1000, 20000, 100, 20000)
        self.corr_hi_spin.set_tooltip_text("No correction above this frequency, the EQ target "
                                           "is held at its level here. 20000 for no limit. Use "
                                           "e.g. when the microphone response is not reliable "
                                           "at high frequencies. Set to 2000 when the "
                                           "measurements rise in the treble as with a "
                                           "microphone in the laptop lid.")
        self._corr_hi_auto = False       # the limit was set for a built-in microphone
        # The design data file whose settings are in the fields, and its
        # Kaiser window beta that has no field
        self._settings_from = ""
        self._settings_noted = ""        # the file of the note of unused settings
        self._fir_beta = f.beta
        self.corr_hi_spin.connect("value-changed", self._on_correct_hi_changed)
        corr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for w in (self.corr_lo_spin, self.corr_hi_spin):
            w.set_hexpand(True)
        corr.append(self.corr_lo_spin)
        corr.append(Gtk.Label(label="-"))
        corr.append(self.corr_hi_spin)
        r = self._grid_row(grid, r, "Correct (Hz)", corr)
        eq_grid = grid
        drc_grid = self._page_grid()
        self._build_drc_left(drc_grid, 0)
        self.left_stack = Gtk.Stack(vhomogeneous=False)
        self.left_stack.add_named(eq_grid, "eq")
        self.left_stack.add_named(drc_grid, "drc")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_bottom(10)
        box.append(shared)
        box.append(self.left_stack)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_child(box)
        return sw

    def _build_center(self) -> Gtk.Widget:
        vpaned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        self.notebook = Gtk.Notebook()
        self.notebook.set_scrollable(True)
        self.plots = {}
        for key, title in PLOT_TABS:
            area = PlotArea()
            self.plots[key] = area
            self.notebook.append_page(area, Gtk.Label(label=title))
        self.page_stack.add_titled(self.notebook, "eq", "EQ")
        self.page_stack.add_titled(self._build_drc_center(), "drc", "DRC")
        self.page_stack.connect("notify::visible-child-name", lambda *_a: self._on_page())
        vpaned.set_start_child(self.page_stack)
        vpaned.set_resize_start_child(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(_heading("Log"))
        self.log_view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw = Gtk.ScrolledWindow(vexpand=True)
        sw.set_child(self.log_view)
        self.log_scroll = sw
        box.append(sw)
        vpaned.set_end_child(box)
        vpaned.set_position(600)
        return vpaned

    def _build_right(self) -> Gtk.Widget:
        self.right_stack = Gtk.Stack()
        self.right_stack.add_named(self._build_eq_right(), "eq")
        self.right_stack.add_named(self._build_drc_right(), "drc")
        return self.right_stack

    def _build_eq_right(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for m in ("start", "end", "top", "bottom"):
            getattr(box, f"set_margin_{m}")(10)
        box.append(_heading("Design summary"))
        self.summary_view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)
        self.summary_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw = Gtk.ScrolledWindow(vexpand=True, min_content_width=280)
        sw.set_child(self.summary_view)
        box.append(sw)
        box.append(_heading("Listen on the target"))
        self.apply_btn = Gtk.Button(label="Apply EQ to speaker")
        self.apply_btn.set_tooltip_text("Write the designed IIR and FIR blobs to the playback EQ "
                                        "controls of the speaker card with sof-ctl")
        self.apply_btn.connect("clicked", lambda _b: self.on_live_eq(True))
        box.append(self.apply_btn)
        self.pass_btn = Gtk.Button(label="Set EQs to pass-through")
        self.pass_btn.connect("clicked", lambda _b: self.on_live_eq(False))
        box.append(self.pass_btn)
        self.drc_check = Gtk.CheckButton(label="Playback DRC on")
        self.drc_check.set_tooltip_text("Switch the playback DRC of the speaker card")
        self.drc_check.connect("toggled", lambda b: self.on_drc(b.get_active()))
        box.append(self.drc_check)
        return box

    def drc_mode(self) -> bool:
        """True when the DRC page is shown."""
        return self.page_stack.get_visible_child_name() == "drc"

    def _on_page(self) -> None:
        """Show the settings and the summary of the page, and point the
        header bar buttons to it."""
        page = "drc" if self.drc_mode() else "eq"
        self.left_stack.set_visible_child_name(page)
        self.right_stack.set_visible_child_name(page)
        if page == "drc":
            self.measure_btn.set_tooltip_text("Measure the speaker distortion with a stepped "
                                              "sine level and frequency sweep")
            self.design_btn.set_label("Propose DRC")
            self.design_btn.set_tooltip_text("Propose the DRC and multiband DRC from the "
                                             "distortion measurement")
            self.export_btn.set_tooltip_text("Write the DRC and multiband DRC blobs and the "
                                             "product configuration as a tar.gz to extract "
                                             "into the UCM2 blobs/sof directory, merged with "
                                             "an EQ tarball in the folder, and the plots")
        else:
            self.measure_btn.set_tooltip_text("Play the MLS from each speaker channel and "
                                              "capture it")
            self.design_btn.set_label("Design EQ")
            self.design_btn.set_tooltip_text("Design the EQ from the checked measurements")
            self.export_btn.set_tooltip_text("Write the UCM2 blobs and product configuration "
                                             "as a tar.gz to extract into the UCM2 blobs/sof "
                                             "directory, and the sof-ctl blobs and plots, "
                                             "into a folder")
        self._update_buttons()

    # -------------------------------------------------------------- helpers

    def log(self, text: str) -> None:
        """Append a line to the log, from any thread."""
        GLib.idle_add(self._append_log, text)

    def _append_log(self, text: str) -> bool:
        buf = self.log_view.get_buffer()
        buf.insert(buf.get_end_iter(), text.rstrip("\n") + "\n")
        adj = self.log_scroll.get_vadjustment()
        GLib.idle_add(lambda: adj.set_value(adj.get_upper()) and False)
        return False

    def _set_summary(self, text: str) -> None:
        self.summary_view.get_buffer().set_text(text)

    def target(self) -> Target:
        """The target of the header bar entry."""
        ssh = self.ssh_entry.get_text().strip()
        return Target(ssh if ssh and ssh != "local" else None)

    def _update_buttons(self) -> None:
        idle = not self.busy
        # The selected speaker, also when the detection picked none
        det = self.detection
        have_dev = det is not None and bool(self._selected_hw(self.speaker_dd, det.playback))
        for w in (self.detect_btn, self.ssh_entry):
            w.set_sensitive(idle)
        if self.drc_mode():
            self.measure_btn.set_sensitive(idle and (have_dev
                                                     or self.thd_sim_check.get_active()))
            self.design_btn.set_sensitive(idle and self.thd_res is not None)
            self.export_btn.set_sensitive(idle and self.drc_prop is not None)
        else:
            self.measure_btn.set_sensitive(idle and have_dev)
            self.design_btn.set_sensitive(idle and any(c.get_active() for c, _r, _p in
                                                       self.meas_rows))
            self.export_btn.set_sensitive(idle and self.design is not None)
        self._drc_update_buttons(idle, have_dev)
        self.apply_btn.set_sensitive(idle and have_dev and self.design is not None)
        self.pass_btn.set_sensitive(idle and have_dev)
        self.drc_check.set_sensitive(idle and have_dev)
        if self.busy:
            self.spinner.start()
        else:
            self.spinner.stop()

    def run_job(self, name: str, work: Callable[[], object],
                done: Optional[Callable[[object], None]] = None) -> None:
        """Run ``work`` in a thread, then ``done(result)`` in the main loop."""
        if self.busy:
            return
        self.busy = True
        self._update_buttons()
        self.log(f"== {name}")

        def finish(result, error) -> bool:
            self.busy = False
            if error is not None:
                self.log(f"Error: {error}")
            elif done is not None:
                try:
                    done(result)
                except Exception as e:  # keep the UI alive on a bad result
                    self.log(f"Error: {e}")
                    self.log(traceback.format_exc())
            self._update_buttons()
            if self._mic_probe_pending:
                self._mic_probe_pending = False
                self._on_mic_selected()
            if self._drc_read_pending:
                self._drc_read_pending = False
                self._on_speaker_selected()
            return False

        def worker() -> None:
            try:
                result = work()
            except Exception as e:
                GLib.idle_add(finish, None, e)
                return
            GLib.idle_add(finish, result, None)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _pcm_label(p: devices.Pcm) -> str:
        return f"{p.hw}  {p.card_name}: {p.desc}"

    def _selected_hw(self, dd: Gtk.DropDown, pcms: List[devices.Pcm]) -> Optional[str]:
        i = dd.get_selected() - self._dd_offset.get(dd, 0)
        if 0 <= i < len(pcms):
            return pcms[i].hw
        return None

    def _set_pcm_model(self, dd: Gtk.DropDown, pcms: List[devices.Pcm],
                       picked: Optional[devices.Pcm], prompt: str, empty: str) -> None:
        """List ``pcms`` in ``dd`` with ``picked`` selected. If the detection
        picked none, a ``prompt`` entry is selected so that no PCM, e.g. an
        HDMI one, is used before the user selects it; a drop-down cannot
        be left without a selection."""
        offs = 1 if pcms and picked not in pcms else 0
        self._dd_offset[dd] = offs
        labels = [self._pcm_label(p) for p in pcms]
        dd.set_model(Gtk.StringList.new(([prompt] if offs else []) + labels or [empty]))
        dd.set_selected(pcms.index(picked) if picked in pcms else 0)

    # ----------------------------------------------------------- measurements

    def add_measurement(self, path: str, checked: bool = True) -> None:
        """Add a measurement file to the list and plot the checked ones."""
        for _c, _r, p in self.meas_rows:
            if os.path.abspath(p) == os.path.abspath(path):
                return
        row = Gtk.Box(spacing=4)
        check = Gtk.CheckButton(label=os.path.basename(path), active=checked)
        check.set_tooltip_text(path)
        check.connect("toggled", self._on_meas_check_toggled)
        row.append(check)
        self.meas_list.append(row)
        self.meas_rows.append((check, row, path))
        self._dmi_from_measurement(path)
        self._on_meas_toggled()

    def _dmi_from_measurement(self, path: str) -> None:
        """Set the DMI vendor and product of the export from a measurement
        file, its comment lines or its file name, so that a design of an
        earlier measurement is exported with the names of the measured
        device."""
        cands = [(self.vendor_entry.get_text().strip(), self.product_entry.get_text().strip())]
        if self.detection is not None:
            cands.append((self.detection.vendor, self.detection.product))
        dirs = [measure.DEFAULT_OUT_ROOT] + ([self._export_dir] if self._export_dir else [])
        vendor, product, src = measure.measurement_dmi(path, cands, dirs)
        name = os.path.basename(path)
        self._dmi_meas = path
        if not vendor:
            # Not the device of the shown names, and its exact names are not
            # known: the file name has them only in a sanitized form, with
            # the microphone after them. Ask for them, an export with the
            # names of another device would install its EQ for the wrong
            # product.
            mid = measure.meas_file_id(path)
            self.vendor_entry.set_text("")
            self.product_entry.set_text("")
            self.vendor_entry.set_placeholder_text(f"{DMI_VENDOR_HINT} ({mid})")
            self.product_entry.set_placeholder_text(f"{DMI_PRODUCT_HINT} ({mid})")
            self.log(f"{name} has no DMI names, enter the exact Vendor and Product of the "
                     f"measured device, e.g. from its /sys/devices/virtual/dmi/id/")
            return
        self.vendor_entry.set_placeholder_text(DMI_VENDOR_HINT)
        self.product_entry.set_placeholder_text(DMI_PRODUCT_HINT)
        if (vendor, product) == cands[0]:
            return
        self.vendor_entry.set_text(vendor)
        self.product_entry.set_text(product)
        how = "file" if src == "file" else "file name"
        self.log(f"DMI {vendor} / {product} from the {how} of {name}")

    def clear_measurements(self) -> None:
        """Remove all measurement files from the list."""
        # Gtk.ListBox.remove_all() is new in GTK 4.12
        while (child := self.meas_list.get_first_child()) is not None:
            self.meas_list.remove(child)
        self.meas_rows = []
        self._dmi_meas = None
        self._on_meas_toggled()

    def checked_measurements(self) -> List[str]:
        """Paths of the checked measurement files."""
        return [p for c, _r, p in self.meas_rows if c.get_active()]

    def _on_meas_check_toggled(self, _check: Gtk.CheckButton) -> None:
        self._on_meas_toggled()

    def _on_meas_toggled(self) -> None:
        if self.design is not None:
            # The design no longer matches the checked measurements
            self.design = None
            self.log("Measurement selection changed, design the EQ again")
        curves = []
        f_range = None
        for check, _r, p in self.meas_rows:
            if not check.get_active():
                continue
            try:
                resp = mls.read_response_txt(p)
                # Also in the try, e.g. no bin for the 1 kHz alignment
                spec = measurement_spec(resp, "")
            except (OSError, ValueError) as e:
                self.log(f"Cannot read {p}, unchecked: {e}")
                # Unchecked so that the design uses the plotted files only,
                # without running this handler again
                check.handler_block_by_func(self._on_meas_check_toggled)
                check.set_active(False)
                check.handler_unblock_by_func(self._on_meas_check_toggled)
                continue
            curves.extend(spec.curves)
            f_range = spec.x_range
        if curves:
            self.plots["measurement"].set_spec(PlotSpec("Measured frequency response", curves,
                                                        x_range=f_range))
        else:
            self.plots["measurement"].set_spec(None)
        self.plots["measured"].set_spec(self._average_spec())
        self._auto_bass()
        self._update_buttons()

    def _auto_bass(self) -> None:
        """Set the IIR fit start and the high-pass for the checked
        measurements, an octave and two octaves under the bass -3 dB point
        of their smoothed average, and the target low-pass, lowered for a
        fast treble roll-off of the average. A single checked EQ design
        data file sets all the design fields from its settings instead."""
        files = self.checked_measurements()
        if not files:
            return
        try:
            stored, path = measurement_settings(files)
        except (OSError, ValueError) as e:
            self.log(f"Cannot read the design settings: {e}")
            stored, path = {}, ""
        if stored:
            if path != self._settings_from:
                self._apply_settings(stored, path)
            return
        if path and path != self._settings_noted:
            self.log(f"The design settings of {os.path.basename(path)} are not used with "
                     "several measurements")
        self._settings_noted = path
        self._settings_from = ""
        self._fir_beta = FirOptions().beta
        try:
            meas = load_measurement(files, verbose=False)
            bass = auto_bass(meas)
            lowpass = auto_lowpass(meas, bass.highpass, self.boost_spin.get_value())
        except (OSError, ValueError):
            return  # _average_spec() logged it
        # A built-in microphone is reliable only in the low and mid band
        corr_hi = auto_correct_up_to(meas)
        if corr_hi is not None:
            if self.corr_hi_spin.get_value() != corr_hi:
                self.corr_hi_spin.set_value(corr_hi)
                self.log(describe_built_in_mic(meas))
            self._corr_hi_auto = True
        elif self._corr_hi_auto:
            self.corr_hi_spin.set_value(self.corr_hi_spin.get_adjustment().get_upper())
            self._corr_hi_auto = False
            self.log("The measurements no longer rise in the treble as with a built-in "
                     "microphone, the correction is not limited at 2 kHz")
        if (bass.fit_from, bass.highpass, lowpass) == (self.fmin_spin.get_value(),
                                                       self.hp_spin.get_value(),
                                                       self.lp_spin.get_value()):
            return
        self.fmin_spin.set_value(bass.fit_from)
        self.hp_spin.set_value(bass.highpass)    # also moves the plotted target
        self.lp_spin.set_value(lowpass)
        self.log(bass.describe())
        self.log(describe_lowpass(lowpass, self.boost_spin.get_value()))

    def _apply_settings(self, stored: dict, path: str) -> None:
        """Set the design fields from the settings of the EQ design data
        file ``path``, instead of the automatic ones, to repeat its design
        or to change some settings of it."""
        lo, hi = stored.get("correct_from_hz"), stored.get("correct_up_to_hz")
        # The correction range first, its handler sets the band ends
        self.corr_lo_spin.set_value(20 if lo is None else lo)
        self.corr_hi_spin.set_value(self.corr_hi_spin.get_adjustment().get_upper()
                                    if hi is None else hi)
        self._corr_hi_auto = False
        fields = [("fitted_biquads", self.nbq_spin), ("highpass_hz", self.hp_spin),
                  ("lowpass_hz", self.lp_spin), ("fit_from_hz", self.fmin_spin),
                  ("fit_to_hz", self.fmax_spin), ("max_boost_db", self.boost_spin),
                  ("headroom_db", self.headroom_spin), ("crest_factor", self.crest_spin),
                  ("fir_length", self.firlen_spin), ("fir_from_hz", self.firmin_spin),
                  ("fir_to_hz", self.firmax_spin)]
        for name, spin in fields:
            if name not in stored:
                continue
            adj = spin.get_adjustment()
            if not adj.get_lower() <= stored[name] <= adj.get_upper():
                self.log(f"The {name} {stored[name]:g} of the design data is outside "
                         f"{adj.get_lower():g} - {adj.get_upper():g}, limited")
            spin.set_value(stored[name])
        if "endpoint" in stored:
            self.endpoint_entry.set_text(stored["endpoint"])
        self._fir_beta = stored.get("fir_kaiser_beta", FirOptions().beta)
        self._settings_from = path
        self.log(f"Design settings from {os.path.basename(path)}")
        if self._fir_beta != FirOptions().beta:
            self.log(f"FIR Kaiser window beta {self._fir_beta:g} of the design data")

    def _on_correct_hi_changed(self, spin: Gtk.SpinButton) -> None:
        """The IIR fit band and the FIR band end at the upper end of the
        correction range, as the design limits them, and return to their
        defaults without the limit."""
        hi = spin.get_value()
        if hi >= spin.get_adjustment().get_upper():
            hi = float("inf")
        self.fmax_spin.set_value(min(LevySmOptions().fmax, hi))
        self.firmax_spin.set_value(min(FirOptions().fmax, hi))

    def _on_eq_target_changed(self, _spin: Gtk.SpinButton) -> None:
        # A design shows its own target until it is designed again
        if self.design is None:
            self.plots["measured"].set_spec(self._average_spec())

    def _average_spec(self) -> Optional[PlotSpec]:
        """The average of the checked measurements that the EQ design uses,
        and its smoothed version, as the design shows them."""
        files = self.checked_measurements()
        if not files:
            return None
        try:
            meas = load_measurement(files, verbose=False)
        except (OSError, ValueError) as e:
            self.log(f"Cannot average the measurements: {e}")
            return None
        n = len(files)
        label = f"Average of {n} measurements" if n > 1 else "Measurement"
        f, m_db, m_db_s, t_db = smoothed_measurement(meas, self.hp_spin.get_value(),
                                                     self.lp_spin.get_value())
        return measured_spec(f, m_db, m_db_s, t_db, label)

    def _choose_file(self, setter: Callable[[str], None]) -> None:
        dlg = Gtk.FileDialog(title="Select file")

        def done(d, res):
            try:
                f = d.open_finish(res)
            except GLib.Error:
                return
            if f is not None:
                setter(f.get_path())
        dlg.open(self, None, done)

    def _choose_meas_files(self) -> None:
        dlg = Gtk.FileDialog(title="Add measurement files")
        flt = Gtk.FileFilter(name="Measurement text files")
        flt.add_pattern("*.txt")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg.set_filters(filters)
        d = self.dir_entry.get_text().strip()
        if d and os.path.isdir(d):
            dlg.set_initial_folder(Gio.File.new_for_path(os.path.abspath(d)))

        def done(dd, res):
            try:
                files = dd.open_multiple_finish(res)
            except GLib.Error:
                return
            for i in range(files.get_n_items()):
                self.add_measurement(files.get_item(i).get_path())
        dlg.open_multiple(self, None, done)

    # ---------------------------------------------------------------- actions

    def on_detect(self) -> None:
        """Detect the PCMs and the DMI names of the target."""
        target = self.target()

        def work():
            det = devices.detect(target)
            card = devices.card_of(det.speaker_hw) if det.speaker_hw else None
            drc = None
            if card is not None:
                # The DRC state is optional, the detection is still valid
                try:
                    drc = prep.get_playback_drc(target, card)
                except TargetError as e:
                    self.log(f"Cannot read the playback DRC state: {e}")
            return det, drc

        def done(result) -> None:
            det, drc = result
            self.detection = det
            self._drc_card = devices.card_of(det.speaker_hw) if det.speaker_hw else None
            self._set_drc_check(bool(drc))
            # Selecting the detected microphone must not probe it again
            self._updating_devices = True
            self._set_pcm_model(self.speaker_dd, det.playback, det.speaker,
                                "(select the speaker)", "(no playback PCMs)")
            self._set_pcm_model(self.mic_dd, det.capture, det.mic,
                                "(select the microphone)", "(no capture PCMs)")
            self._updating_devices = False
            current = (self.vendor_entry.get_text().strip(),
                       self.product_entry.get_text().strip())
            if self._dmi_meas is not None and current != (det.vendor, det.product):
                # The export is for the device of the loaded measurement
                self.log(f"Keeping the DMI names of {os.path.basename(self._dmi_meas)}, "
                         f"a new measurement is named for the target")
            else:
                if det.vendor:
                    self.vendor_entry.set_text(det.vendor)
                if det.product:
                    self.product_entry.set_text(det.product)
            self._apply_capture_caps(det.rec_format, det.mic_channels)
            self.log(f"Target {target.name}: DMI {det.vendor or '?'} / {det.product or '?'}")
            self.log(f"Speaker {det.speaker_hw} ({det.speaker.reason if det.speaker else '-'}), "
                     f"microphone {det.mic_hw} ({det.mic.reason if det.mic else '-'}), "
                     f"{det.rec_format}, {det.mic_channels} channels")
            if det.mic is None or not devices.is_measurement_mic(det.mic.card_name + " "
                                                                 + det.mic.card_id):
                self.log("Note: no calibrated measurement microphone (UMM-6/UMIK/miniDSP) "
                         "detected")
            self._update_buttons()

        self.run_job("Detect devices", work, done)

    def _on_target_changed(self) -> None:
        """Forget the detected devices of the previous target, so that the
        measurement and the live controls do not use its card numbers."""
        if self.detection is None:
            return
        self.detection = None
        self._drc_card = None
        self._updating_devices = True
        self._dd_offset.clear()
        self.speaker_dd.set_model(Gtk.StringList.new(["(detect the devices)"]))
        self.mic_dd.set_model(Gtk.StringList.new(["(detect the devices)"]))
        self._updating_devices = False
        # The DMI names of the previous target would export its config if
        # the new target has none
        if self._dmi_meas is None:
            self.vendor_entry.set_text("")
            self.product_entry.set_text("")
        self.log("Target changed, detect the devices again")
        self._update_buttons()

    def _apply_capture_caps(self, fmt: Optional[str], nch: Optional[int]) -> None:
        """Default the capture format and channels to the probed device
        capabilities, the channels to the device maximum."""
        if nch:
            self.mic_ch_spin.set_range(1, nch)
            self.mic_ch_spin.set_value(nch)
        if fmt in REC_FORMATS:
            self.fmt_dd.set_selected(REC_FORMATS.index(fmt))
        elif fmt is None:
            self.log("The microphone offers none of the capture formats "
                     + ", ".join(REC_FORMATS) + ", the measurement will fail")

    def _on_speaker_selected(self) -> None:
        """Read the playback DRC state of a newly selected speaker card, so
        that the DRC check shows the state of the card it switches."""
        det = self.detection
        if self._updating_devices or det is None:
            return
        spk = self._selected_hw(self.speaker_dd, det.playback)
        card = devices.card_of(spk) if spk else None
        if card is None or card == self._drc_card:
            return
        if self.busy:
            # Read when the running job is done
            self._drc_read_pending = True
            return
        self._drc_card = card
        target = self.target()

        def work():
            try:
                return prep.get_playback_drc(target, card)
            except TargetError as e:
                self.log(f"Cannot read the playback DRC state: {e}")
                return None

        def done(drc) -> None:
            spk_now = self._selected_hw(self.speaker_dd, det.playback)
            if self.detection is not det or devices.card_of(spk_now or "") != card:
                # The selection changed during the read, read the new card
                self._drc_read_pending = True
                return
            # No DRC switch or no state: show it off
            self._set_drc_check(bool(drc))

        self.run_job(f"Read the playback DRC state of card {card}", work, done)

    def _on_mic_selected(self) -> None:
        """Probe the capture format and channels of a newly selected
        microphone."""
        det = self.detection
        if self._updating_devices or det is None:
            return
        if self.busy:
            # Probe when the running job is done
            self._mic_probe_pending = True
            return
        mic = self._selected_hw(self.mic_dd, det.capture)
        if not mic:
            return
        target = self.target()

        def done(caps) -> None:
            if self.detection is not det or self._selected_hw(self.mic_dd, det.capture) != mic:
                # The selection changed during the probe, probe the new one
                self._mic_probe_pending = True
                return
            fmt, nch = caps
            self._apply_capture_caps(fmt, nch)
            self.log(f"Microphone {mic}: {fmt}, up to {nch} channels")

        self.run_job(f"Probe microphone {mic}", lambda: devices.probe_capture(target, mic), done)

    def on_measure(self) -> None:
        """Run the MLS measurement with the selected devices."""
        det = self.detection
        if det is None:
            return
        target = self.target()
        spk = self._selected_hw(self.speaker_dd, det.playback)
        mic = self._selected_hw(self.mic_dd, det.capture)
        if not spk or not mic:
            self.log("Select the speaker and the microphone first")
            return
        cfg = measure.MeasureConfig(
            speaker=spk, mic=mic, speaker_channels=self.spk_ch_spin.get_value_as_int(),
            mic_channels=self.mic_ch_spin.get_value_as_int(),
            rec_format=REC_FORMATS[self.fmt_dd.get_selected()],
            calibration=self.cal_entry.get_text().strip() or None)
        data_dir = self.dir_entry.get_text().strip() or "."
        mic_pcm = devices.find_pcm(det.capture, mic)
        # The measured device is the target, the entries may have the names
        # of a loaded earlier measurement of another device
        vendor = det.vendor or self.vendor_entry.get_text().strip()
        product = det.product or self.product_entry.get_text().strip()
        parts = [devices.sanitize_id(s) for s in (vendor, product) if devices.sanitize_id(s)]
        base_id = "_".join(parts + [devices.mic_tag(mic_pcm, mic)]) or "unknown"
        do_prep = self.prep_check.get_active()

        def work():
            if do_prep:
                # A PrepError stops the job, the measurement would include
                # the DSP processing
                try:
                    prep.prep_devices(target, [spk, mic], log=self.log)
                finally:
                    # Show the DRC state also if the prep or the
                    # measurement fails after the DRC was switched off
                    card = devices.card_of(spk)
                    if card is not None:
                        self._post_drc_state(target, card)
            res = measure.measure(target, cfg, log=self.log)
            meas_id = measure.unique_id(data_dir, base_id)
            files = measure.save_result(res, data_dir, meas_id, vendor=vendor,
                                        product=product)
            spec = measurement_spec(res.response, f"Measured frequency response: {meas_id}")
            png = os.path.join(data_dir, f"mls-{meas_id}.png")
            save_png(spec, png)
            return res, files + [png]

        def done(result) -> None:
            res, files = result
            for fn in files:
                self.log(f"Wrote {fn}")
            if res.warnings:
                self.log("Check the levels: " + "; ".join(res.warnings))
            self.add_measurement(files[0], checked=True)
            self.notebook.set_current_page(0)

        self.run_job("Measure", work, done)

    def _post_drc_state(self, target: Target, card: int) -> None:
        """Read the playback DRC state of ``card`` in a job thread and show
        it in the check box, without waiting for the job to finish."""
        try:
            state = prep.get_playback_drc(target, card)
        except TargetError as e:
            self.log(f"Cannot read the playback DRC state: {e}")
            return

        def show() -> bool:
            self._set_drc_check(bool(state))
            return False
        GLib.idle_add(show)

    def _set_drc_check(self, on: bool) -> None:
        # Reflect the DRC state without writing it to the target again
        self._drc_guard = True
        self.drc_check.set_active(on)
        self.drc_check2.set_active(on)
        self._drc_guard = False

    def _design_options(self):
        lo = self.corr_lo_spin.get_value()
        hi = self.corr_hi_spin.get_value()
        opt = LevySmOptions(n_bq=self.nbq_spin.get_value_as_int(),
                            highpass=self.hp_spin.get_value(),
                            lowpass=self.lp_spin.get_value(),
                            fmin=self.fmin_spin.get_value(), fmax=self.fmax_spin.get_value(),
                            max_boost=self.boost_spin.get_value(),
                            f_correct_lo=lo if lo > 20 else None,
                            f_correct_hi=hi if hi < 20000 else None)
        length = self.firlen_spin.get_value_as_int()
        fir = FirOptions(length=length + (1 - length % 2) if length else 0,
                         fmin=self.firmin_spin.get_value(), fmax=self.firmax_spin.get_value(),
                         beta=self._fir_beta)
        return opt, fir, self.headroom_spin.get_value(), self.crest_spin.get_value()

    def _on_firlen_changed(self, spin: Gtk.SpinButton) -> None:
        """Step between 0, no FIR, and the shortest FIR, the lengths between
        are not designed."""
        v = spin.get_value_as_int()
        if 0 < v < MIN_FIR_LENGTH:
            v = 0 if self._firlen_prev >= MIN_FIR_LENGTH else MIN_FIR_LENGTH
            spin.set_value(v)
        self._firlen_prev = v

    def on_design(self) -> None:
        """Design the EQ from the checked measurements."""
        files = self.checked_measurements()
        if not files:
            return
        opts_used = self._design_options()
        opt, fir, headroom, crest = opts_used

        def work():
            meas = load_measurement(files, verbose=False)
            return design_blobs(meas, opt, fir, verbose=False, headroom_db=headroom,
                                crest=crest)

        def done(res: DesignResult) -> None:
            if self.checked_measurements() != files:
                self.log("Measurement selection changed during the design, design the EQ again")
                return
            if self._design_options() != opts_used:
                self.log("Design options changed during the design, design the EQ again")
                return
            self.design = res
            self._design_opts = opts_used
            for key, spec in design_specs(res.eq):
                if key in self.plots:
                    self.plots[key].set_spec(spec)
            tabs = [k for k, _t in PLOT_TABS]
            self.notebook.set_current_page(tabs.index("target_vs_achieved"))
            self._set_summary(self._summary_text(res, files))
            self.log(clip_summary(res.clip).splitlines()[-1])

        self.run_job(f"Design EQ from {len(files)} measurement(s)", work, done)

    def _summary_text(self, res: DesignResult, files: List[str]) -> str:
        eq = res.eq
        lines = ["Measurements:"] + [f"  {os.path.basename(f)}" for f in files]
        lines.append("")
        lines.append("Target: " + " + ".join(f"{peq_name(row[0])} {row[1]:g} Hz"
                                             for row in eq.parametric_target_response))
        fixed = " + ".join(f"{peq_name(row[0])} {row[1]:g} Hz" for row in eq.peq)
        p = eq.iir_extra_zpk[1]
        if not len(p):
            lines.append(f"IIR: {fixed or 'gain'} only, no fitted biquads")
        else:
            lines.append(f"IIR: {fixed} + fitted biquads, poles:" if fixed
                         else "IIR: fitted biquads, poles:")
        for pp in p[np.imag(p) >= 0]:
            lines.append(f"  f = {abs(np.angle(pp)) * eq.fs / (2 * np.pi):7.1f} Hz  "
                         f"r = {abs(pp):.4f}")
        lines.append("")
        kind = "minimum" if eq.fir_minph_used else "linear"
        if not eq.enable_fir:
            lines.append("FIR: pass-through")
        else:
            lines.append(f"FIR: {eq.fir_length} taps, {kind} phase, band "
                         f"[{eq.fmin_fir:g}, {eq.fmax_fir:g}] Hz")
        if eq.enable_fir and eq.fir_deviation:
            lines.append("  deviation min/lin phase: {:.2f} / {:.2f} dB RMS".format(
                eq.fir_deviation[0], eq.fir_deviation[2]))
        lines.append(f"Blobs: IIR {len(res.iir_blob)} bytes, FIR {len(res.fir_blob)} bytes")
        lines.append("")
        c = res.clip
        lines.append("Programme noise (seed 2):")
        for row in _clip_rows(c):
            lines.append("  " + row)
        lines.append(f"  {'Crest factor':<17s}{eq.norm_program_noise_crest:6.1f}")
        lines.append(f"  {'Input RMS':<17s}{c.in_rms_db:+6.1f} dBFS")
        lines.append(f"  {'Output RMS':<17s}{c.out_rms_db:+6.1f} dBFS")
        lines.append(f"  {'RMS change':<17s}{c.out_rms_db - c.in_rms_db:+6.1f} dB")
        lines.append(f"  {'Headroom target':<17s}{eq.norm_program_noise_margin_db:6.1f} dB")
        lines.append(clip_summary(c).splitlines()[-1])
        lines.append("")
        # The RMS change above is the electrical level, nearly the same for
        # every EQ, the heard change follows the EQ shape
        lines.append("Heard through the speaker:")
        lines.append(f"  {'Loudness change':<17s}{res.loudness_db:+6.1f} dB")
        lines.append(f"  {'EQ gain at 1 kHz':<17s}{res.gain_1k_db:+6.1f} dB")
        lines.append("  (K-weighted programme noise)")
        return "\n".join(lines)

    def _design_is_current(self) -> bool:
        """True if there is a design and the design options are still the
        ones it was made with, so that Export and Apply do not use
        coefficients of other settings than shown."""
        if self.design is None:
            return False
        if self._design_options() != self._design_opts:
            self.log("Design options changed, design the EQ again")
            return False
        return True

    def on_export(self) -> None:
        """Write the design into a folder chosen by the user."""
        if not self._design_is_current():
            return
        vendor = self.vendor_entry.get_text().strip()
        product = self.product_entry.get_text().strip()
        endpoint = self.endpoint_entry.get_text().strip()
        try:
            # The names are also directories and files of the UCM2 tree
            validate_dmi_field("sys_vendor", vendor)
            validate_dmi_field("product_name", product)
            validate_endpoint(endpoint)
        except ValueError as e:
            self.log(f"Export: {e}")
            return
        dlg = Gtk.FileDialog(title="Export UCM2 tarball into folder")

        def chosen(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            if folder is not None:
                self._export_to(folder.get_path(), vendor, product, endpoint)
        dlg.select_folder(self, None, chosen)

    def _export_to(self, out: str, vendor: str, product: str, endpoint: str) -> None:
        self._export_dir = out
        design = self.design
        blob_root = self.blobroot_entry.get_text().strip() or UCM_BLOB_ROOT
        target = self.target()

        def work():
            return export_ucm_tarball(design, vendor, product, endpoint, out, target,
                                      blob_root=blob_root, plot_dir=os.path.join(out, "plots"),
                                      log=self.log)

        def done(files) -> None:
            for fn in files:
                self.log(f"Wrote {fn}")
            for line in tarball_install_hint(files[0], blob_root):
                self.log(line)

        self.run_job("Export", work, done)

    def on_live_eq(self, apply: bool) -> None:
        """Write the designed or the pass-through blobs to the speaker card."""
        det = self.detection
        spk = self._selected_hw(self.speaker_dd, det.playback) if det else None
        card = devices.card_of(spk) if spk else None
        if card is None:
            return
        target = self.target()
        if apply:
            if not self._design_is_current():
                return
            blobs = (self.design.iir_blob, self.design.fir_blob)
        else:
            blobs = prep.pass_blobs()

        def work():
            return prep.set_playback_eq(target, card, blobs[0], blobs[1], log=self.log)

        def done(n) -> None:
            self.log(f"{n} playback EQ control(s) written on card {card}")

        self.run_job("Apply EQ" if apply else "EQs to pass-through", work, done)

    def on_drc(self, on: bool) -> None:
        """Switch the playback DRC of the speaker card."""
        if getattr(self, "_drc_guard", False):
            return
        det = self.detection
        spk = self._selected_hw(self.speaker_dd, det.playback) if det else None
        card = devices.card_of(spk) if spk else None
        if card is None:
            return
        target = self.target()

        def work():
            try:
                return prep.set_playback_drc(target, card, on, log=self.log)
            except TargetError as e:
                # Some switches may have been set before the failure, show
                # the state the switches have now
                try:
                    state = prep.get_playback_drc(target, card)
                except TargetError:
                    state = None
                return e, state

        def done(result) -> None:
            if isinstance(result, tuple):
                err, state = result
                self.log(f"Error: {err}")
                self._set_drc_check(bool(state) if state is not None else not on)
            elif result == 0:
                self.log(f"No playback DRC switch on card {card}")
                self._set_drc_check(False)
            else:
                # Both pages show the same switch
                self._set_drc_check(on)

        self.run_job(f"Playback DRC {'on' if on else 'off'}", work, done)


# Gtk.FileDialog is new in GTK 4.10
MIN_GTK = (4, 10)


def load_css(provider: Gtk.CssProvider, css: str) -> None:
    """Load ``css`` into ``provider``. load_from_string() is new in GTK
    4.12, older GTK 4 versions have only load_from_data(), which is
    deprecated since 4.12."""
    if hasattr(provider, "load_from_string"):
        provider.load_from_string(css)
    else:
        provider.load_from_data(css.encode())


class SofEqApp(Gtk.Application):
    """GTK application of sof-eq."""

    def __init__(self, ssh: Optional[str] = None, data_dir: str = "sof_eq_data",
                 meas_files: Optional[List[str]] = None, detect: bool = True) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.ssh = ssh
        self.data_dir = data_dir
        self.meas_files = meas_files or []
        self.detect = detect
        self.win: Optional[SofEqWindow] = None

    def do_activate(self) -> None:
        display = Gdk.Display.get_default()
        if display:
            apply_dark_theme(display)
            provider = Gtk.CssProvider()
            load_css(provider, APP_CSS)
            Gtk.StyleContext.add_provider_for_display(display, provider,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        if not self.win:
            self.win = SofEqWindow(self, self.ssh, self.data_dir, self.meas_files)
            if self.detect:
                GLib.idle_add(lambda: self.win.on_detect() and False)
        self.win.present()


def display_available() -> bool:
    """True if GTK can open a display."""
    return bool(Gtk.init_check()) and Gdk.Display.get_default() is not None


def run_gui(ssh: Optional[str] = None, data_dir: str = "sof_eq_data",
            meas_files: Optional[List[str]] = None, detect: bool = True) -> int:
    """Start the GUI, returns the exit status."""
    if not display_available():
        print("sof-eq: no display available for the GUI")
        return 1
    have = (Gtk.get_major_version(), Gtk.get_minor_version())
    if have < MIN_GTK:
        print(f"sof-eq: the GUI needs GTK {MIN_GTK[0]}.{MIN_GTK[1]} or later for Gtk.FileDialog, "
              f"found {have[0]}.{have[1]}. The command line tool works without it.")
        return 1
    return SofEqApp(ssh, data_dir, meas_files, detect).run([])
