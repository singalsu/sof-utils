# SPDX-License-Identifier: BSD-3-Clause
"""DRC page of the sof-eq user interface: the distortion sweep, the DRC
and multiband DRC proposal, listening to it on the target and the UCM2
tarball export. A mixin of gui.SofEqWindow, which provides the device
selection, the log, the jobs and the plot areas."""

from __future__ import annotations

import math
import os
from typing import List, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from . import devices, drc_blob, drc_eq, thd  # noqa: E402
from . import drc_design as dd  # noqa: E402
from .drc_data import read_drc_settings  # noqa: E402
from .plot import drc_specs, save_png, thd_specs  # noqa: E402
from .target import Target  # noqa: E402
from .ucm_conf import (UCM_BLOB_ROOT, tarball_install_hint, validate_dmi_field,  # noqa: E402
                       validate_endpoint)

DRC_PLOT_TABS = [("map", "Heat map"), ("distortion", "Distortion"), ("limit", "Limit"),
                 ("output", "DRC output"), ("bands", "Crossover bands"),
                 ("curves", "Static curves")]
BAND_CHOICES = ["Recommend", "1 (DRC)", "2", "3", "4"]
INPUT_CHOICES = ["Programme signal", "Full scale sine"]    # dd.INPUT_MODELS
VOLUME_CHOICES = ["Hardware, after DRC", "Software, before DRC"]    # dd.VOLUME_KINDS


class DrcPage:
    """The DRC page widgets and actions of the main window."""

    # ------------------------------------------------------------------ UI

    def _init_drc(self) -> None:
        self.thd_res: Optional[thd.ThdResult] = None
        self.thd_id = ""
        self.drc_prop: Optional[dd.Proposal] = None
        self._drc_opts = None       # _drc_options() of the proposal
        self._drc_eq: Optional[drc_eq.EqInfo] = None
        # The EQ of a loaded DRC design data file, used until the EQ page
        # has a new design (its id at the load), and its band tolerance
        self._drc_stored_eq: Optional[drc_eq.EqInfo] = None
        self._drc_stored_design: Optional[int] = None
        self._drc_band_tol = dd.DEFAULT_BAND_TOL_DB

    def _build_drc_left(self, grid: Gtk.Grid, r: int) -> int:
        from .gui import _heading, _spin

        grid.attach(_heading("Distortion sweep"), 0, r, 2, 1)
        r += 1
        self.thd_fmin_spin = _spin(20, 10000, 10, thd.DEFAULT_F_MIN)
        r = self._grid_row(grid, r, "From (Hz)", self.thd_fmin_spin)
        self.thd_fmax_spin = _spin(100, 10000, 100, thd.DEFAULT_F_MAX)
        r = self._grid_row(grid, r, "To (Hz)", self.thd_fmax_spin)
        self.thd_octave_check = Gtk.CheckButton(label="Octave steps, 1/3 octave if off")
        grid.attach(self.thd_octave_check, 0, r, 2, 1)
        r += 1
        lv = thd.parse_levels(thd.DEFAULT_LEVELS)
        self.thd_lo_spin = _spin(-60, 0, 1, lv[0])
        self.thd_hi_spin = _spin(-60, 0, 1, lv[-1])
        self.thd_step_spin = _spin(1, 12, 1, lv[1] - lv[0])
        r = self._grid_row(grid, r, "Lowest level (dBFS)", self.thd_lo_spin)
        r = self._grid_row(grid, r, "Highest level (dBFS)", self.thd_hi_spin)
        r = self._grid_row(grid, r, "Level step (dB)", self.thd_step_spin)
        self.thd_thr_spin = _spin(0.1, 50, 0.5, thd.DEFAULT_THRESHOLD_PCT, digits=1)
        self.thd_thr_spin.set_tooltip_text("A frequency is not played any more after its "
                                           "THD+N exceeds this")
        r = self._grid_row(grid, r, "Threshold (%)", self.thd_thr_spin)
        self.thd_chan_spin = _spin(0, 8, 1, 0)
        self.thd_chan_spin.set_tooltip_text("The speaker channel to play, 0 plays all")
        r = self._grid_row(grid, r, "Play channel", self.thd_chan_spin)
        self.thd_volume_check = Gtk.CheckButton(label="SOF gains to the maximum", active=True)
        self.thd_volume_check.set_tooltip_text("Set the SOF gains of the endpoint to the "
                                               "maximum during the sweep and restore them "
                                               "after it, so the limits are in the dBFS scale "
                                               "of the DRC output")
        grid.attach(self.thd_volume_check, 0, r, 2, 1)
        r += 1
        self.thd_sim_check = Gtk.CheckButton(label="Simulated speaker")
        self.thd_sim_check.set_tooltip_text("Run the sweep with a simulated speaker, no "
                                            "devices are used")
        self.thd_sim_check.connect("toggled", lambda _b: self._update_buttons())
        grid.attach(self.thd_sim_check, 0, r, 2, 1)
        r += 1
        file_box = Gtk.Box(spacing=4)
        self.thd_entry = Gtk.Entry(placeholder_text="thd-<id>.csv")
        self.thd_entry.set_hexpand(True)
        self.thd_entry.connect("activate", lambda e: self.load_thd(e.get_text().strip()))
        btn = Gtk.Button(label="…")
        btn.set_tooltip_text("Load a distortion measurement")
        btn.connect("clicked", lambda _b: self._choose_thd_file())
        file_box.append(self.thd_entry)
        file_box.append(btn)
        r = self._grid_row(grid, r, "Measurement", file_box)

        o = dd.DesignOptions()
        grid.attach(_heading("DRC design"), 0, r, 2, 1)
        r += 1
        self.drc_bands_dd = Gtk.DropDown.new_from_strings(BAND_CHOICES)
        self.drc_bands_dd.set_tooltip_text("Number of multiband DRC bands, the blobs have "
                                           "both the single band DRC and the multiband DRC")
        r = self._grid_row(grid, r, "Bands", self.drc_bands_dd)
        self.drc_margin_spin = _spin(0, 12, 0.5, o.margin_db, digits=1)
        r = self._grid_row(grid, r, "Margin (dB)", self.drc_margin_spin)
        self.drc_volume_dd = Gtk.DropDown.new_from_strings(VOLUME_CHOICES)
        self.drc_volume_dd.set_selected(dd.VOLUME_KINDS.index(dd.DEFAULT_VOLUME))
        self.drc_volume_dd.set_tooltip_text(
            "The speaker volume control, sets the boost and the max reduction. Hardware: a "
            "codec or amplifier gain after the DRC, the DRC compresses at every volume, so "
            "lightly. Software: the PipeWire volume or a DSP gain before the DRC, the boost "
            "lifts quiet content and the compression works at a high volume. Set from the "
            "measurement")
        self.drc_volume_dd.connect("notify::selected", self._on_drc_volume)
        r = self._grid_row(grid, r, "Volume control", self.drc_volume_dd)
        self.drc_boost_spin = _spin(0, 30, 1, o.boost_db, digits=1)
        self.drc_boost_spin.set_tooltip_text("Gain of the signals under the thresholds, the "
                                             "EQ level loss is added to it")
        r = self._grid_row(grid, r, "Boost (dB)", self.drc_boost_spin)
        self.drc_knee_spin = _spin(0, 30, 1, o.knee, digits=1)
        r = self._grid_row(grid, r, "Knee (dB)", self.drc_knee_spin)
        self.drc_ratio_spin = _spin(1, 100, 1, o.ratio, digits=1)
        r = self._grid_row(grid, r, "Ratio", self.drc_ratio_spin)
        self.drc_ignore_spin = _spin(0, 80, 5, o.ignore_db, digits=0)
        self.drc_ignore_spin.set_tooltip_text("Ignore the lowest and highest frequencies whose "
                                              "response is this much under 1 kHz, 0 keeps all")
        r = self._grid_row(grid, r, "Ignore under (dB)", self.drc_ignore_spin)
        self.drc_input_dd = Gtk.DropDown.new_from_strings(INPUT_CHOICES)
        self.drc_input_dd.set_tooltip_text("The DRC input of the design: the programme signal "
                                           "through the EQ at full scale, or a full scale sine "
                                           "at each frequency, the strict worst case that "
                                           "limits a single band DRC by its worst frequency")
        r = self._grid_row(grid, r, "Design input", self.drc_input_dd)
        self.drc_maxred_spin = _spin(0, 40, 1, o.max_reduction_db, digits=0)
        self.drc_maxred_spin.set_tooltip_text("The most gain reduction of a band at full scale, "
                                              "the boost is lowered to keep it. Heavy "
                                              "compression pumps audibly. 0 for no limit")
        r = self._grid_row(grid, r, "Max reduction (dB)", self.drc_maxred_spin)
        self.drc_notch_check = Gtk.CheckButton(label="Notch narrow dips (multiband)",
                                               active=o.notch)
        grid.attach(self.drc_notch_check, 0, r, 2, 1)
        r += 1
        self.drc_eq_check = Gtk.CheckButton(label="Design with the EQ", active=True)
        self.drc_eq_check.set_tooltip_text("Use the EQ in front of the DRC: the EQ blob files "
                                           "below, else the EQ of a loaded DRC design data "
                                           "file until the EQ page has a new design, else the "
                                           "EQ designed on the EQ page")
        grid.attach(self.drc_eq_check, 0, r, 2, 1)
        r += 1
        self.drc_eq_iir_entry = Gtk.Entry(placeholder_text="EQ design of the EQ page")
        r = self._grid_row(grid, r, "EQ IIR blob", self._file_row(self.drc_eq_iir_entry))
        self.drc_eq_fir_entry = Gtk.Entry(placeholder_text="EQ design of the EQ page")
        r = self._grid_row(grid, r, "EQ FIR blob", self._file_row(self.drc_eq_fir_entry))
        return r

    def _file_row(self, entry: Gtk.Entry) -> Gtk.Widget:
        box = Gtk.Box(spacing=4)
        entry.set_hexpand(True)
        btn = Gtk.Button(label="…")
        btn.connect("clicked", lambda _b: self._choose_file(entry.set_text))
        box.append(entry)
        box.append(btn)
        return box

    def _build_drc_center(self) -> Gtk.Widget:
        from .gui import PlotArea

        self.drc_notebook = Gtk.Notebook()
        self.drc_notebook.set_scrollable(True)
        self.drc_plots = {}
        for key, title in DRC_PLOT_TABS:
            area = PlotArea("No data yet: measure the distortion, or load a measurement")
            self.drc_plots[key] = area
            self.drc_notebook.append_page(area, Gtk.Label(label=title))
        return self.drc_notebook

    def _build_drc_right(self) -> Gtk.Widget:
        from .gui import _heading

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for m in ("start", "end", "top", "bottom"):
            getattr(box, f"set_margin_{m}")(10)
        box.append(_heading("DRC summary"))
        self.drc_summary_view = Gtk.TextView(editable=False, monospace=True,
                                             cursor_visible=False)
        self.drc_summary_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        sw = Gtk.ScrolledWindow(vexpand=True, min_content_width=280)
        sw.set_child(self.drc_summary_view)
        box.append(sw)
        box.append(_heading("Listen on the target"))
        self.drc_apply_btn = Gtk.Button(label="Apply DRC to speaker")
        self.drc_apply_btn.set_tooltip_text("Write the DRC or multiband DRC blob into the "
                                            "playback DRC bytes controls of the speaker card "
                                            "and switch it on")
        self.drc_apply_btn.connect("clicked", lambda _b: self.on_apply_drc())
        box.append(self.drc_apply_btn)
        self.drc_check2 = Gtk.CheckButton(label="Playback DRC on")
        self.drc_check2.set_tooltip_text("Switch the playback DRC of the speaker card")
        self.drc_check2.connect("toggled", lambda b: self.on_drc(b.get_active()))
        box.append(self.drc_check2)
        return box

    def _set_drc_summary(self, text: str) -> None:
        self.drc_summary_view.get_buffer().set_text(text)

    def _drc_update_buttons(self, idle: bool, have_dev: bool) -> None:
        self.drc_apply_btn.set_sensitive(idle and have_dev and self.drc_prop is not None)
        self.drc_check2.set_sensitive(idle and have_dev)

    # -------------------------------------------------------- measurement

    def _choose_thd_file(self) -> None:
        dlg = Gtk.FileDialog(title="Load a distortion measurement")
        flt = Gtk.FileFilter(name="Distortion measurements")
        flt.add_pattern("thd-*.csv")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg.set_filters(filters)
        d = self.dir_entry.get_text().strip()
        if d and os.path.isdir(d):
            dlg.set_initial_folder(Gio.File.new_for_path(os.path.abspath(d)))

        def done(dlg_, res):
            try:
                f = dlg_.open_finish(res)
            except GLib.Error:
                return
            if f is not None:
                self.load_thd(f.get_path())
        dlg.open(self, None, done)

    def _on_drc_volume(self, *_a) -> None:
        """Set the boost and the max reduction of the volume control."""
        boost, max_red = dd.VOLUME_PRESETS[dd.VOLUME_KINDS[self.drc_volume_dd.get_selected()]]
        self.drc_boost_spin.set_value(boost)
        self.drc_maxred_spin.set_value(max_red)

    def load_thd(self, path: str) -> None:
        """Load a thd-<id>.csv measurement and propose the DRC. A DRC design
        data file sets the DRC fields and the EQ from its settings."""
        if not path:
            return
        try:
            res = thd.read_csv(path)
        except (OSError, ValueError, KeyError) as e:
            self.log(f"Cannot read {path}: {e}")
            return
        try:
            stored, stored_eq = read_drc_settings(path)
        except (OSError, ValueError) as e:
            self.log(f"Cannot read the DRC design settings: {e}")
            stored, stored_eq = {}, None
        base = os.path.basename(path)
        base = base[:-4] if base.endswith(".csv") else base
        self._set_thd(res, base[4:] if base.startswith("thd-") else base, path)
        self.log(f"Loaded {path}")
        if stored:
            self._apply_drc_settings(stored, stored_eq, path)
        self.on_propose()

    def _apply_drc_settings(self, stored: dict, stored_eq, path: str) -> None:
        """Set the DRC fields and the EQ in front of the DRC from the
        settings of the DRC design data file ``path``, to repeat its design
        or to change some settings of it. The volume control is in its
        measurement, the boost and max reduction follow it."""
        bands = stored.get("bands")
        self.drc_bands_dd.set_selected(bands if bands in range(1, len(BAND_CHOICES)) else 0)
        for name, spin in (("margin_db", self.drc_margin_spin),
                           ("boost_db", self.drc_boost_spin),
                           ("knee_db", self.drc_knee_spin), ("ratio", self.drc_ratio_spin),
                           ("ignore_db", self.drc_ignore_spin),
                           ("max_reduction_db", self.drc_maxred_spin)):
            if name in stored:
                adj = spin.get_adjustment()
                if not adj.get_lower() <= stored[name] <= adj.get_upper():
                    self.log(f"The {name} {stored[name]:g} of the DRC design data is outside "
                             f"{adj.get_lower():g} - {adj.get_upper():g}, limited")
                spin.set_value(stored[name])
        if "notch" in stored:
            self.drc_notch_check.set_active(stored["notch"])
        if stored.get("input") in dd.INPUT_MODELS:
            self.drc_input_dd.set_selected(dd.INPUT_MODELS.index(stored["input"]))
        if "endpoint" in stored:
            self.endpoint_entry.set_text(stored["endpoint"])
        self._drc_band_tol = stored.get("band_tol_db", dd.DEFAULT_BAND_TOL_DB)
        if stored.get("eq_loss_db") is not None and stored_eq is not None:
            self._drc_stored_eq = drc_eq.eq_from_response(
                stored_eq[0], stored_eq[1], stored["eq_loss_db"],
                f"the response in {os.path.basename(path)}")
            self._drc_stored_eq.loss_kind = "design data"
            self._drc_stored_design = id(self.design) if self.design is not None else None
            self.drc_eq_check.set_active(True)
            self.drc_eq_iir_entry.set_text("")
            self.drc_eq_fir_entry.set_text("")
            eq_note = (", the EQ of the design data until the EQ page has a new design or "
                       "EQ blob files are given")
        else:
            self.drc_eq_check.set_active(False)
            eq_note = ", designed without an EQ as it was"
        self.log(f"DRC design settings from {os.path.basename(path)}{eq_note}")

    def _set_thd(self, res: thd.ThdResult, meas_id: str, path: str) -> None:
        self.thd_res = res
        # The settings of a DRC design data file are set after this
        self._drc_stored_eq = None
        self._drc_band_tol = dd.DEFAULT_BAND_TOL_DB
        self.thd_id = meas_id
        self.thd_entry.set_text(path)
        self.drc_prop = None
        for key, spec in thd_specs(res, meas_id):
            self.drc_plots[key].set_spec(spec)
        for key in ("output", "bands", "curves"):
            self.drc_plots[key].set_spec(None)
        self.drc_notebook.set_current_page(0)
        # The DMI names of the measurement if none are given
        if res.vendor and not self.vendor_entry.get_text().strip():
            self.vendor_entry.set_text(res.vendor)
        if res.product and not self.product_entry.get_text().strip():
            self.product_entry.set_text(res.product)
        # The volume control of the measured device sets the defaults
        if res.volume in dd.VOLUME_KINDS:
            i = dd.VOLUME_KINDS.index(res.volume)
            if self.drc_volume_dd.get_selected() != i:
                self.drc_volume_dd.set_selected(i)
            else:
                self._on_drc_volume()
        self._set_drc_summary("\n".join(self._thd_summary()))
        self._update_buttons()

    def _thd_summary(self) -> List[str]:
        res = self.thd_res
        if res is None:
            return []
        lines = list(thd.report(res))
        lines += [f"Warning: {w}" for w in res.warnings]
        return lines

    def _thd_config(self) -> Optional[thd.ThdConfig]:
        """The sweep of the widgets, None with a message if not valid."""
        f_lo, f_hi = self.thd_fmin_spin.get_value(), self.thd_fmax_spin.get_value()
        if f_lo >= f_hi:
            self.log("The sweep start frequency must be under the end frequency")
            return None
        freqs = thd.band_freqs(f_lo, f_hi, 1 if self.thd_octave_check.get_active() else 3)
        lo, hi = self.thd_lo_spin.get_value(), self.thd_hi_spin.get_value()
        step = self.thd_step_spin.get_value()
        if lo > hi:
            self.log("The lowest level must not be over the highest level")
            return None
        levels = thd.parse_levels(f"{lo:g}:{hi:g}:{step:g}")
        sim = self.thd_sim_check.get_active()
        nch = self.spk_ch_spin.get_value_as_int()
        chan = self.thd_chan_spin.get_value_as_int()
        if chan > nch:
            self.log(f"The play channel must be 0 - {nch}")
            return None
        if sim:
            return thd.ThdConfig("", "", freqs=freqs, levels_db=levels,
                                 threshold_pct=self.thd_thr_spin.get_value(), simulate=True)
        det = self.detection
        spk = self._selected_hw(self.speaker_dd, det.playback) if det else None
        mic = self._selected_hw(self.mic_dd, det.capture) if det else None
        if not spk or not mic:
            self.log("Select the speaker and the microphone first")
            return None
        from .gui import REC_FORMATS
        return thd.ThdConfig(spk, mic, speaker_channels=nch, play_channel=chan or None,
                             mic_channels=self.mic_ch_spin.get_value_as_int(),
                             rec_format=REC_FORMATS[self.fmt_dd.get_selected()],
                             freqs=freqs, levels_db=levels,
                             threshold_pct=self.thd_thr_spin.get_value())

    def on_measure_thd(self) -> None:
        """Ask for a confirmation, the sweep is loud, then run it."""
        cfg = self._thd_config()
        if cfg is None:
            return
        if cfg.simulate:
            self._run_thd(cfg)
            return
        vol = " at the maximum volume" if self.thd_volume_check.get_active() else ""
        dlg = Gtk.AlertDialog(
            message="Measure the speaker distortion?",
            detail=f"The speaker plays sine bursts up to {cfg.levels_db[-1]:+g} dBFS{vol}, "
                   f"at most {thd.sweep_time_s(len(cfg.freqs), len(cfg.levels_db)):.0f} s. "
                   "Protect your hearing.")
        dlg.set_buttons(["Cancel", "Start"])
        dlg.set_cancel_button(0)
        dlg.set_default_button(0)

        def chosen(d, res):
            try:
                if d.choose_finish(res) == 1:
                    self._run_thd(cfg)
            except GLib.Error:
                pass
        dlg.choose(self, None, chosen)

    def _run_thd(self, cfg: thd.ThdConfig) -> None:
        target = Target() if cfg.simulate else self.target()
        data_dir = self.dir_entry.get_text().strip() or "."
        endpoint = self.endpoint_entry.get_text().strip() or "speaker"
        do_prep = self.prep_check.get_active()
        max_vol = self.thd_volume_check.get_active()
        vendor = self.vendor_entry.get_text().strip()
        product = self.product_entry.get_text().strip()
        det = self.detection
        if cfg.simulate:
            base_id = "simulated"
        else:
            parts = [devices.sanitize_id(s) for s in (vendor, product) if devices.sanitize_id(s)]
            mic_pcm = devices.find_pcm(det.capture, cfg.mic) if det else None
            base_id = "_".join(parts + [devices.mic_tag(mic_pcm, cfg.mic)]) or "unknown"

        def work():
            if cfg.simulate:
                res = thd.measure_thd(target, cfg, log=self.log)
            else:
                try:
                    res = thd.measure_device(target, cfg, endpoint, do_prep, max_vol,
                                             log=self.log)
                finally:
                    card = devices.card_of(cfg.speaker)
                    if card is not None and do_prep:
                        self._post_drc_state(target, card)
                res.vendor, res.product = vendor, product
            meas_id = thd.unique_id(data_dir, base_id)
            files = thd.save_result(res, data_dir, meas_id)
            for stem, spec in thd_specs(res, meas_id):
                fn = os.path.join(data_dir, f"thd-{meas_id}-{stem}.png")
                save_png(spec, fn)
                files.append(fn)
            return res, meas_id, files

        def done(result) -> None:
            res, meas_id, files = result
            for fn in files:
                self.log(f"Wrote {fn}")
            for w in res.warnings:
                self.log(f"Warning: {w}")
            # The design uses the measurement as saved, rounded as in the
            # file, so that the DRC design data repeats it
            try:
                res = thd.read_csv(files[0])
            except (OSError, ValueError, KeyError) as e:
                self.log(f"Cannot read {files[0]} back, the design uses the sweep: {e}")
            self._set_thd(res, meas_id, files[0])
            self.on_propose()

        self.run_job("Measure distortion", work, done)

    # ------------------------------------------------------------ proposal

    def _drc_options(self):
        """The design options of the widgets, comparable for currency."""
        i = self.drc_bands_dd.get_selected()
        return (i if i > 0 else None, self.drc_margin_spin.get_value(),
                self.drc_boost_spin.get_value(), self.drc_knee_spin.get_value(),
                self.drc_ratio_spin.get_value(), self.drc_ignore_spin.get_value(),
                self.drc_notch_check.get_active(), self.drc_eq_check.get_active(),
                self.drc_eq_iir_entry.get_text().strip(),
                self.drc_eq_fir_entry.get_text().strip(),
                id(self.design) if self.design is not None else None,
                dd.INPUT_MODELS[self.drc_input_dd.get_selected()],
                self.drc_maxred_spin.get_value(),
                dd.VOLUME_KINDS[self.drc_volume_dd.get_selected()])

    def _find_drc_eq(self, opts) -> Optional[drc_eq.EqInfo]:
        """The EQ in front of the DRC: the blob files, else the EQ page
        design. Raises OSError or ValueError on a bad blob file."""
        use, iir, fir = opts[7], opts[8], opts[9]
        if not use:
            return None
        if iir or fir:
            return drc_eq.load_eq_files(iir or None, fir or None)
        design_id = id(self.design) if self.design is not None else None
        if self._drc_stored_eq is not None and design_id == self._drc_stored_design:
            return self._drc_stored_eq
        if self.design is not None:
            eq = drc_eq.eq_from_blobs(self.design.iir_blob, self.design.fir_blob)
            # The speaker response of the design is known: the loudness
            # loss heard through the speaker
            if eq is not None and math.isfinite(self.design.loudness_db):
                eq.loss_db = -self.design.loudness_db
                eq.loss_kind = "loudness through the speaker"
            return eq
        return None

    def on_propose(self) -> None:
        """Propose the DRC and multiband DRC from the measurement."""
        res = self.thd_res
        if res is None:
            return
        opts = self._drc_options()
        bands, margin, boost, knee, ratio, ignore, notch = opts[:7]
        try:
            eq = self._find_drc_eq(opts)
        except (OSError, ValueError) as e:
            self.log(f"Cannot read the EQ blobs: {e}")
            return
        opt = dd.DesignOptions(margin_db=margin, knee=knee, ratio=ratio, boost_db=boost,
                               band_tol_db=self._drc_band_tol,
                               notch=notch, ignore_db=ignore, input_model=opts[11],
                               max_reduction_db=opts[12], volume=opts[13])
        if eq is not None:
            drc_eq.use_eq(opt, eq)

        def work():
            return dd.propose(res, opt, bands)

        def done(prop) -> None:
            if self.thd_res is not res or self._drc_options() != opts:
                self.log("The measurement or the DRC options changed, propose again")
                return
            self.drc_prop = prop
            self._drc_opts = opts
            self._drc_eq = eq
            for key, spec in drc_specs(prop, self.thd_id):
                self.drc_plots[key].set_spec(spec)
            if prop.recommended is None or prop.recommended.num_bands == 1:
                self.drc_plots["bands"].set_spec(None)
            self.drc_notebook.set_current_page(3)
            src = "from the measurement" if res.volume == opts[13] else "chosen"
            lines = [f"Volume control: {thd.VOLUME_NAMES[opts[13]]} ({src})"]
            if eq is not None:
                lines += [f"EQ: {', '.join(eq.paths)}",
                          f"  {eq.loss_kind} loss {eq.loss_db:.1f} dB, added to the boost", ""]
            else:
                lines += ["EQ: none, the boost is over the DRC input level", ""]
            lines += list(dd.report(prop)) + [""] + self._thd_summary()
            self._set_drc_summary("\n".join(lines))
            if prop.recommended is None:
                self.log("No DRC proposal for the measurement")

        self.run_job("Propose DRC", work, done)

    def _drc_is_current(self) -> bool:
        if self.drc_prop is None:
            return False
        if self._drc_options() != self._drc_opts:
            self.log("DRC options changed, propose the DRC again")
            return False
        return True

    # ---------------------------------------------------- apply and export

    def on_apply_drc(self) -> None:
        """Write the proposal into the playback DRC controls of the speaker."""
        if not self._drc_is_current():
            return
        det = self.detection
        spk = self._selected_hw(self.speaker_dd, det.playback) if det else None
        card = devices.card_of(spk) if spk else None
        if card is None:
            return
        target = self.target()
        prop = self.drc_prop
        endpoint = self.endpoint_entry.get_text().strip() or "speaker"

        def work():
            try:
                return drc_blob.apply_blobs(target, card, prop, endpoint, log=self.log)
            finally:
                self._post_drc_state(target, card)

        def done(n) -> None:
            self.log(f"Wrote {n} DRC control(s) of card {card}")

        self.run_job("Apply DRC", work, done)

    def on_export_drc(self) -> None:
        """Write the DRC blobs tarball into a folder chosen by the user."""
        if not self._drc_is_current():
            return
        vendor = self.vendor_entry.get_text().strip()
        product = self.product_entry.get_text().strip()
        endpoint = self.endpoint_entry.get_text().strip()
        try:
            validate_dmi_field("sys_vendor", vendor)
            validate_dmi_field("product_name", product)
            validate_endpoint(endpoint)
        except ValueError as e:
            self.log(f"Export: {e}")
            return
        dlg = Gtk.FileDialog(title="Export DRC UCM2 tarball into folder")

        def chosen(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            if folder is not None:
                self._export_drc_to(folder.get_path(), vendor, product, endpoint)
        dlg.select_folder(self, None, chosen)

    def _export_drc_to(self, out: str, vendor: str, product: str, endpoint: str) -> None:
        prop = self.drc_prop
        meas_id = self.thd_id
        blob_root = self.blobroot_entry.get_text().strip() or UCM_BLOB_ROOT
        target = self.target()

        def work():
            files = drc_blob.export_ucm_tarball(prop, vendor, product, endpoint, out, target,
                                                blob_root, log=self.log)
            pdir = os.path.join(out, "plots")
            os.makedirs(pdir, exist_ok=True)
            for stem, spec in drc_specs(prop, meas_id):
                fn = os.path.join(pdir, f"drc-{meas_id}-{stem}.png")
                save_png(spec, fn)
                files.append(fn)
            return files

        def done(files) -> None:
            for fn in files:
                self.log(f"Wrote {fn}")
            for line in tarball_install_hint(files[0], blob_root):
                self.log(line)

        self.run_job("Export DRC", work, done)
