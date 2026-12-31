# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the sof-eq GTK4 user interface, skipped without a display."""

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
MEAS = os.path.join(DATA, "mls_synthetic_speaker.txt")

try:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gio, GLib, Gtk
except (ImportError, ValueError):
    Gtk = None


@unittest.skipIf(Gtk is None, "GTK4 PyGObject is not available")
class TestGui(unittest.TestCase):
    def setUp(self):
        Gtk.init_check()
        if Gdk.Display.get_default() is None:
            self.skipTest("No GDK display available for GTK4 widget instantiation")
        from sof_eq import gui
        cls = type(self)
        if getattr(cls, "app", None) is None:
            # One registered application for the tests, windows must be
            # added after the application startup
            cls.app = Gtk.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)
            cls.app.register(None)
        self.win = gui.SofEqWindow(cls.app, None, "sof_eq_data", [MEAS])

    def tearDown(self):
        if hasattr(self, "win"):
            self.win.destroy()

    def _wait(self, cond, timeout=60.0):
        ctx = GLib.MainContext.default()
        t0 = time.monotonic()
        while not cond() and time.monotonic() - t0 < timeout:
            ctx.iteration(False)
            time.sleep(0.01)
        return cond()

    def test_measurement_loaded_and_plotted(self):
        self.assertEqual(self.win.checked_measurements(), [MEAS])
        self.assertIsNotNone(self.win.plots["measurement"].spec)
        # The response the design uses, before the design
        spec = self.win.plots["measured"].spec
        self.assertEqual(spec.title, "Measured response used for the EQ design")
        self.assertTrue(spec.curves[0].label.startswith("Measurement ("))
        # With its smoothed version and the target, also before the design
        self.assertEqual([c.label.split(" (")[0] for c in spec.curves],
                         ["Measurement", "Smoothed", "Target"])
        self.assertTrue(spec.curves[2].reference)
        # The IIR fit starts an octave and the high-pass is two octaves under
        # the bass -3 dB point
        from sof_eq.generate import auto_bass, load_measurement, smoothed_measurement
        bass = auto_bass(load_measurement([MEAS], verbose=False))
        self.assertIsNotNone(bass.corner)
        self.assertEqual(self.win.fmin_spin.get_value(), bass.fit_from)
        self.assertEqual(self.win.hp_spin.get_value(), bass.highpass)
        self.assertEqual(bass.highpass, round(bass.corner / 4))
        # The smoothed response is at 0 dB at 1 kHz, the measured one is
        # moved by the same offset
        import numpy as np
        from sof_eq.plot import level_at
        raw, smooth = spec.curves[0], spec.curves[1]
        self.assertAlmostEqual(level_at(smooth.x, smooth.y), 0.0, places=6)
        _f, m_db, m_db_s, _t = smoothed_measurement(load_measurement([MEAS], verbose=False))
        np.testing.assert_allclose(np.asarray(raw.y) - np.asarray(smooth.y), m_db - m_db_s,
                                   atol=1e-9)
        # The target follows the high-pass: 12 dB/octave, about -12 dB at
        # half the corner frequency

        def target_at(hz):
            c = self.win.plots["measured"].spec.curves[2]
            return float(np.interp(hz, c.x, c.y))
        hp = bass.highpass
        self.assertAlmostEqual(target_at(hp), -3.0, delta=0.5)
        self.win.hp_spin.set_value(2 * hp)
        self.assertAlmostEqual(target_at(2 * hp), -3.0, delta=0.5)
        self.assertLess(target_at(hp), -10.0)
        self.win.hp_spin.set_value(hp)
        # And the low-pass, 10 kHz by default
        self.assertAlmostEqual(target_at(10000.0), -3.0, delta=0.5)
        self.win.lp_spin.set_value(16000)
        self.assertAlmostEqual(target_at(16000.0), -3.0, delta=0.5)
        self.assertGreater(target_at(10000.0), -1.0)
        self.assertTrue(self.win.design_btn.get_sensitive())
        self.assertFalse(self.win.export_btn.get_sensitive())
        self.assertFalse(self.win.measure_btn.get_sensitive())

    def test_highpass_only_design(self):
        w = self.win
        w.nbq_spin.set_value(0)
        w.firlen_spin.set_value(0)
        self.assertEqual(w.firlen_spin.get_value_as_int(), 0)
        w.on_design()
        self.assertTrue(self._wait(lambda: not w.busy and w.design is not None))
        self.assertEqual(len(w.design.eq.iir_extra_zpk[1]), 0)
        self.assertFalse(w.design.eq.enable_fir)
        buf = w.summary_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        hp = w.hp_spin.get_value()
        self.assertIn(f"IIR: HP2 {hp:g} Hz only, no fitted biquads", text)
        self.assertIn("FIR: pass-through", text)
        # A flat EQ above the high-pass, as heard and at 1 kHz
        self.assertAlmostEqual(w.design.loudness_db, w.design.gain_1k_db, delta=0.5)
        # The FIR length steps between 0 and the shortest FIR
        w.firlen_spin.set_value(1)
        self.assertEqual(w.firlen_spin.get_value_as_int(), 15)
        w.firlen_spin.set_value(13)
        self.assertEqual(w.firlen_spin.get_value_as_int(), 0)

    def test_average_of_measurements(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            # A second measurement 6 dB higher above 2 kHz
            with open(MEAS) as fh:
                rows = [r.replace(",", " ").split() for r in fh
                        if r.strip() and not r.startswith(("#", "%"))]
            path = os.path.join(d, "second.txt")
            with open(path, "w") as fh:
                for r in rows:
                    # The file has several traces, they are averaged
                    f, m = float(r[0]), sum(map(float, r[1:])) / len(r[1:])
                    fh.write(f"{f} {m + (6.0 if f > 2000 else 0.0)}\n")
            self.win.add_measurement(path)
            spec = self.win.plots["measured"].spec
            self.assertTrue(spec.curves[0].label.startswith("Average of 2 measurements"))
            # The average is 3 dB up above 2 kHz
            c = spec.curves[0]
            f = np.asarray(c.x)
            k = np.argmin(abs(f - 4000))
            one = [sum(map(float, r[1:])) / len(r[1:]) for r in rows]
            fo = [float(r[0]) for r in rows]
            ref = np.interp(4000, fo, one) - np.interp(1000, fo, one)
            at_1k = float(np.interp(1000.0, f, np.asarray(c.y)))
            self.assertAlmostEqual(float(np.asarray(c.y)[k]) - at_1k - ref, 3.0, delta=0.5)
            # Unchecked, the tab follows the checked measurements
            self.win.meas_rows[1][0].set_active(False)
            self.assertTrue(self.win.plots["measured"].spec.curves[0].label
                            .startswith("Measurement ("))

    def test_design_and_export(self):
        import numpy as np
        before = self.win.plots["measured"].spec.curves[1]
        self.win.lp_spin.set_value(16000)
        self.win.on_design()
        self.assertTrue(self._wait(lambda: not self.win.busy and self.win.design is not None))
        self.assertIsNotNone(self.win.plots["equalized"].spec)
        # The design shows the averaged and the smoothed response it used
        self.assertEqual([c.label.split(" (")[0] for c in self.win.plots["measured"].spec.curves],
                         ["Average of the measurements", "Smoothed", "Target"])
        # The smoothed curve before the design is the one of the design
        after = self.win.plots["measured"].spec.curves[1]
        np.testing.assert_allclose(np.asarray(before.x), np.asarray(after.x))
        np.testing.assert_allclose(np.asarray(before.y), np.asarray(after.y), atol=1e-9)
        self.assertEqual(self.win.notebook.get_current_page(), 2)
        self.assertTrue(self.win.export_btn.get_sensitive())
        buf = self.win.summary_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        hp = self.win.hp_spin.get_value()
        self.assertIn(f"Target: HP2 {hp:g} Hz + LP2 16000 Hz", text)
        self.assertIn("Programme noise", text)
        self.assertIn(f"IIR: HP2 {hp:g} Hz + fitted biquads", text)
        self.assertRegex(text, r"Crest factor +3.0\n")
        self.assertRegex(text, r"Input RMS +-9.5 dBFS")
        self.assertRegex(text, r"Headroom target +0.0 dB")
        self.assertRegex(text, r"Loudness change +-\d+\.\d dB")
        self.assertRegex(text, r"EQ gain at 1 kHz +-\d+\.\d dB")
        # The table rows fit the narrow summary pane without wrapping
        rows = text.split("Programme noise (seed 2):")[1].split("\n\n")[0].splitlines()[1:-1]
        self.assertTrue(rows)
        for row in rows:
            self.assertLessEqual(len(row), 40, row)
        import tarfile
        from sof_eq.target import Target, TargetError
        installed = ('# sof-eq headphone EQ begin\n'
                     'Define.PostMixerAnalogPlaybackHeadphoneIirBlob "hp.bin"\n'
                     '# sof-eq headphone EQ end\n')
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Target, "read_file_if_exists", return_value=installed) as rf:
            self.win._export_to(d, "ACME", "LAPTOP-1", "speaker")
            self.assertTrue(self._wait(lambda: not self.win.busy))
            self.assertTrue(rf.call_args[0][0].endswith("/product_configs/ACME/LAPTOP-1.conf"))
            # Only the tarball, the sof-ctl blobs and the plots, no UCM2 tree
            self.assertEqual(sorted(os.listdir(d)),
                             ["plots", "sof-ctl", "speaker_acme_laptop_1_ucm2.tar.gz"])
            self.assertEqual(len(os.listdir(os.path.join(d, "plots"))), 4)
            with tarfile.open(os.path.join(d, "speaker_acme_laptop_1_ucm2.tar.gz")) as tar:
                names = tar.getnames()
                conf = tar.extractfile("product_configs/ACME/LAPTOP-1.conf").read().decode()
                owners = {(m.uid, m.gid) for m in tar.getmembers()}
        self.assertIn("ipc4/eq_iir/speaker_acme_laptop_1_iir.bin", names)
        self.assertIn("ipc4/eq_fir/speaker_acme_laptop_1_fir.bin", names)
        self.assertFalse(any(n.startswith(("/", "..")) for n in names))
        self.assertEqual(owners, {(0, 0)})
        # The installed headphone EQ is kept in the merged product config
        self.assertIn("HeadphoneIirBlob", conf)
        self.assertIn("speaker_acme_laptop_1_iir.bin", conf)
        # A failed read of the installed config is not taken as a missing
        # file, nothing is exported
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Target, "read_file_if_exists",
                                  side_effect=TargetError("ssh: connect failed")):
            self.win._export_to(d, "ACME", "LAPTOP-1", "speaker")
            self.assertTrue(self._wait(lambda: not self.win.busy))
            self.assertEqual(os.listdir(d), [])
        # A changed design option is not exported with the old design
        self.win.nbq_spin.set_value(self.win.nbq_spin.get_value() + 1)
        self.assertFalse(self.win._design_is_current())
        self.win.nbq_spin.set_value(self.win.nbq_spin.get_value() - 1)
        self.assertTrue(self.win._design_is_current())
        # Unchecking a measurement drops the design, it no longer matches
        self.win.meas_rows[0][0].set_active(False)
        self.assertIsNone(self.win.design)
        self.assertFalse(self.win.export_btn.get_sensitive())

    def test_design_options(self):
        opt, fir, headroom, crest = self.win._design_options()
        self.assertEqual(headroom, 0)
        self.assertEqual(crest, 3.0)
        # The high-pass of the loaded measurement, see auto_bass()
        from sof_eq.generate import auto_bass, load_measurement
        self.assertEqual(opt.highpass,
                         auto_bass(load_measurement([MEAS], verbose=False)).highpass)
        # The target low-pass of the loaded measurement, see auto_lowpass(),
        # the field can be changed before the design
        from sof_eq.generate import auto_lowpass
        self.assertEqual(opt.lowpass, auto_lowpass(load_measurement([MEAS], verbose=False),
                                                   opt.highpass, opt.max_boost))
        self.win.lp_spin.set_value(7000)
        self.assertEqual(self.win._design_options()[0].lowpass, 7000)
        self.assertIsNone(opt.f_correct_lo)
        self.assertIsNone(opt.f_correct_hi)
        self.win.hp_spin.set_value(120)
        self.win.corr_lo_spin.set_value(300)
        self.win.corr_hi_spin.set_value(6000)
        self.win.headroom_spin.set_value(1.5)
        self.win.crest_spin.set_value(2.0)
        opt, fir, headroom, crest = self.win._design_options()
        self.assertEqual((opt.highpass, opt.f_correct_lo, opt.f_correct_hi), (120, 300, 6000))
        self.assertEqual((headroom, crest), (1.5, 2.0))

    def test_mic_selection_probes_channels(self):
        from sof_eq import devices
        pcms = [devices.Pcm(0, 6, "sofhdadsp", "sof-hda-dsp", "DMIC Raw"),
                devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")]
        det = devices.Detection([], pcms, None, pcms[1], None, "hw:2,0", "", "", "S16_LE", 2)
        self.win.detection = det
        self.win._updating_devices = True
        self.win.mic_dd.set_model(Gtk.StringList.new(["dmic", "umm6"]))
        self.win.mic_dd.set_selected(1)
        self.win._updating_devices = False
        with mock.patch.object(devices, "probe_capture", return_value=("S32_LE", 4)) as probe:
            self.win.mic_dd.set_selected(0)
            self.assertTrue(self._wait(lambda: probe.called and not self.win.busy))
        probe.assert_called_once()
        self.assertEqual(probe.call_args[0][1], "hw:0,6")
        self.assertEqual(self.win.mic_ch_spin.get_value_as_int(), 4)
        self.assertEqual(self.win.mic_ch_spin.get_range()[1], 4)
        self.assertEqual(self.win.fmt_dd.get_selected(), 1)

    def test_clear(self):
        self.win.clear_measurements()
        self.assertEqual(self.win.checked_measurements(), [])
        self.assertIsNone(self.win.plots["measurement"].spec)
        self.assertFalse(self.win.design_btn.get_sensitive())
        self.assertIsNone(self.win.meas_list.get_first_child())


    def test_drc_failure_restores_check(self):
        from sof_eq import devices, prep
        pcms = [devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")]
        self.win.detection = devices.Detection(pcms, [], pcms[0], None, "hw:0,0", None, "", "")
        self.win._updating_devices = True
        self.win.speaker_dd.set_model(Gtk.StringList.new(["hw:0,0"]))
        self.win._updating_devices = False
        self.win._set_drc_check(True)
        fail = prep.TargetError("amixer failed")
        # The state cannot be read either: show the state before the click
        with mock.patch.object(prep, "set_playback_drc", side_effect=fail), \
                mock.patch.object(prep, "get_playback_drc", side_effect=fail):
            self.win.drc_check.set_active(False)
            self.assertTrue(self._wait(lambda: not self.win.busy))
        self.assertTrue(self.win.drc_check.get_active())
        # Switching on failed after one switch was set: show the read state
        self.win._set_drc_check(False)
        with mock.patch.object(prep, "set_playback_drc", side_effect=fail), \
                mock.patch.object(prep, "get_playback_drc", return_value=True):
            self.win.drc_check.set_active(True)
            self.assertTrue(self._wait(lambda: not self.win.busy))
        self.assertTrue(self.win.drc_check.get_active())
        with mock.patch.object(prep, "set_playback_drc", side_effect=fail), \
                mock.patch.object(prep, "get_playback_drc", return_value=False):
            self.win.drc_check.set_active(False)
            self.assertTrue(self._wait(lambda: not self.win.busy))
        self.assertFalse(self.win.drc_check.get_active())
        # No DRC switch on the card: the check does not stay on
        self.win._set_drc_check(False)
        with mock.patch.object(prep, "set_playback_drc", return_value=0):
            self.win.drc_check.set_active(True)
            self.assertTrue(self._wait(lambda: not self.win.busy))
        self.assertFalse(self.win.drc_check.get_active())

    def test_drc_check_follows_prep_when_measurement_fails(self):
        from sof_eq import devices, measure, prep
        play = [devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")]
        cap = [devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")]
        self.win.detection = devices.Detection(play, cap, play[0], cap[0], "hw:0,0", "hw:2,0",
                                               "", "")
        self.win._drc_card = 0
        self.win._updating_devices = True
        self.win.speaker_dd.set_model(Gtk.StringList.new(["hw:0,0"]))
        self.win.mic_dd.set_model(Gtk.StringList.new(["hw:2,0"]))
        self.win._updating_devices = False
        self.win.prep_check.set_active(True)
        for prep_fail in (False, True):
            self.win._set_drc_check(True)
            prep_mock = mock.Mock(side_effect=prep.PrepError("blob write failed")
                                  if prep_fail else None)
            with mock.patch.object(prep, "prep_passthrough", prep_mock), \
                    mock.patch.object(prep, "get_playback_drc", return_value=False), \
                    mock.patch.object(measure, "measure",
                                      side_effect=measure.MeasureError("no signal")):
                self.win.on_measure()
                self.assertTrue(self._wait(lambda: not self.win.busy))
                self._wait(lambda: not self.win.drc_check.get_active(), timeout=1.0)
            self.assertFalse(self.win.drc_check.get_active())

    def test_speaker_picked_by_hand_enables_buttons(self):
        from sof_eq import devices
        # Only HDMI PCMs: the detection picks no speaker
        pcms = [devices.Pcm(0, 3, "sofhdadsp", "sof-hda-dsp", "HDMI1"),
                devices.Pcm(0, 4, "sofhdadsp", "sof-hda-dsp", "HDMI2")]
        self.assertFalse(self.win.measure_btn.get_sensitive())
        self.win.detection = devices.Detection(pcms, [], None, None, None, None, "", "")
        self.win._drc_card = 0          # no DRC read job for the selection
        self.win.speaker_dd.set_model(Gtk.StringList.new(["", ""]))
        self.win.speaker_dd.set_selected(1)
        self.assertTrue(self.win.measure_btn.get_sensitive())
        self.assertTrue(self.win.pass_btn.get_sensitive())

    def test_no_speaker_picked_needs_a_selection(self):
        from sof_eq import devices
        hdmi = [devices.Pcm(0, 3, "sofhdadsp", "sof-hda-dsp", "HDMI1")]
        det = devices.Detection(hdmi, [], None, None, None, None, "", "")
        self.win.detection = det
        self.win._drc_card = 0          # no DRC read job for the selection
        self.win._set_pcm_model(self.win.speaker_dd, det.playback, None,
                                "(select the speaker)", "(no playback PCMs)")
        # The prompt is selected, not the HDMI PCM
        self.assertIsNone(self.win._selected_hw(self.win.speaker_dd, det.playback))
        self.assertFalse(self.win.measure_btn.get_sensitive())
        self.win.speaker_dd.set_selected(1)
        self.assertEqual(self.win._selected_hw(self.win.speaker_dd, det.playback), "hw:0,3")
        self.assertTrue(self.win.measure_btn.get_sensitive())

    def test_target_change_clears_dmi_names(self):
        from sof_eq import devices
        # The names of the detected target, no loaded measurement has them
        self.win.clear_measurements()
        self.win.detection = devices.Detection([], [], None, None, None, None, "ACME", "L1")
        self.win.vendor_entry.set_text("ACME")
        self.win.product_entry.set_text("L1")
        self.win.ssh_entry.set_text("root@other")
        self.win._on_target_changed()
        self.assertEqual(self.win.vendor_entry.get_text(), "")
        self.assertEqual(self.win.product_entry.get_text(), "")

    def test_dmi_names_from_a_loaded_measurement(self):
        import numpy as np
        from sof_eq import devices, measure, mls, prep
        resp = mls.read_response_txt(MEAS)
        res = measure.MeasureResult(resp, np.zeros((100, 1)))
        w = self.win
        with tempfile.TemporaryDirectory() as d:
            new = measure.save_result(res, d, "dell_inc_precision_5490_umm_6-7",
                                      vendor="Dell Inc.", product="Precision 5490")[0]
            old = measure.save_result(res, d, "dell_inc_precision_5490_umm_6-6")[0]
            w.add_measurement(new)
            self.assertEqual(w.vendor_entry.get_text(), "Dell Inc.")
            self.assertEqual(w.product_entry.get_text(), "Precision 5490")
            # The earlier measurement without the names, by its file name
            w.clear_measurements()
            w.vendor_entry.set_text("")
            w.product_entry.set_text("")
            w.add_measurement(old)
            self.assertEqual(w.vendor_entry.get_text(), "Dell Inc.")
            self.assertEqual(w.product_entry.get_text(), "Precision 5490")
            # The detected target does not replace the names of the loaded
            # measurement, the export is for the measured device
            pcms = [devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")]
            det = devices.Detection(pcms, [], pcms[0], None, "hw:0,0", None, "LENOVO",
                                    "21AJS29M0Q")
            with mock.patch.object(devices, "detect", return_value=det), \
                    mock.patch.object(prep, "get_playback_drc", return_value=False):
                w.on_detect()
                self.assertTrue(self._wait(lambda: not w.busy))
            self.assertEqual(w.vendor_entry.get_text(), "Dell Inc.")
            # Without loaded measurements the target names are used
            w.clear_measurements()
            with mock.patch.object(devices, "detect", return_value=det), \
                    mock.patch.object(prep, "get_playback_drc", return_value=False):
                w.on_detect()
                self.assertTrue(self._wait(lambda: not w.busy))
            self.assertEqual(w.vendor_entry.get_text(), "LENOVO")
            self.assertEqual(w.product_entry.get_text(), "21AJS29M0Q")
            # An earlier measurement of another device whose names are not
            # known: the names are asked, the names of the local device are
            # not exported for it
            other = measure.save_result(res, d, "lenovo_83jx_cubilux_ca7-2")[0]
            w.add_measurement(other)
            self.assertEqual(w.vendor_entry.get_text(), "")
            self.assertEqual(w.product_entry.get_text(), "")
            self.assertEqual(w.vendor_entry.get_placeholder_text(),
                             "DMI sys_vendor (lenovo_83jx_cubilux_ca7-2)")
            self.assertEqual(w.product_entry.get_placeholder_text(),
                             "DMI product_name (lenovo_83jx_cubilux_ca7-2)")
            with mock.patch.object(devices, "detect", return_value=det), \
                    mock.patch.object(prep, "get_playback_drc", return_value=False):
                w.on_detect()
                self.assertTrue(self._wait(lambda: not w.busy))
            self.assertEqual(w.vendor_entry.get_text(), "")
            # Once entered, the other measurements of the device match them
            w.vendor_entry.set_text("LENOVO")
            w.product_entry.set_text("83JX")
            w.add_measurement(measure.save_result(res, d, "lenovo_83jx_cubilux_ca7-3")[0])
            self.assertEqual(w.product_entry.get_text(), "83JX")
            self.assertEqual(w.vendor_entry.get_placeholder_text(), "DMI sys_vendor")
            self.assertEqual(w.product_entry.get_placeholder_text(), "DMI product_name")

    def test_built_in_mic_limits_the_correction(self):
        # The correction ends at 2 kHz for a measurement that rises in the
        # treble as with a microphone in the laptop lid, not for others
        import numpy as np
        x = np.loadtxt(MEAS, delimiter=",", comments="#")
        x[:, 1:] += np.interp(np.log(x[:, :1]), np.log([1, 2000, 10000, 1e5]), [0, 0, 20, 20])
        with tempfile.TemporaryDirectory() as d:
            lid = os.path.join(d, "mls-acme_laptop_1_dmic.txt")
            np.savetxt(lid, x, delimiter=", ", fmt="%.3f")
            self.assertEqual(self.win.corr_hi_spin.get_value(), 20000)
            self.win.add_measurement(lid, checked=True)
            self.win.meas_rows[0][0].set_active(False)          # the synthetic speaker
            self.assertEqual(self.win.checked_measurements(), [lid])
            self.assertEqual(self.win.corr_hi_spin.get_value(), 2000)
            opt, fir, _h, _c = self.win._design_options()
            self.assertEqual(opt.f_correct_hi, 2000)
            # The IIR fit and FIR bands show the limit the design uses
            self.assertEqual((opt.fmax, fir.fmax), (2000, 2000))
            self.win.meas_rows[0][0].set_active(True)
            self.win.meas_rows[1][0].set_active(False)
            self.assertEqual(self.win.corr_hi_spin.get_value(), 20000)
            opt, fir, _h, _c = self.win._design_options()
            self.assertIsNone(opt.f_correct_hi)
            self.assertEqual((opt.fmax, fir.fmax), (8000, 12000))

    def test_design_data_sets_the_fields(self):
        # A single checked EQ design data file sets the design fields from
        # its settings, to repeat its design
        from sof_eq import generate
        from sof_eq.levy_sm import LevySmOptions
        opt = LevySmOptions(n_bq=2, highpass=95.0, lowpass=6500.0, fmin=180.0, max_boost=6.0,
                            f_correct_hi=3000.0)
        fir = generate.FirOptions(length=47, beta=5.5)
        with tempfile.TemporaryDirectory() as d:
            res = generate.generate("ACME", "LAPTOP-1", "headphone", MEAS, out_root=d, opt=opt,
                                    verbose=False, fir_opt=fir, headroom_db=2.0, crest=4.0)
            data = res.files[5]
            self.win.add_measurement(data, checked=True)
            self.win.meas_rows[0][0].set_active(False)          # the synthetic speaker
            self.assertEqual(self.win.checked_measurements(), [data])
            got_opt, got_fir, headroom, crest = self.win._design_options()
            self.assertEqual(got_opt, LevySmOptions(n_bq=2, highpass=95.0, lowpass=6500.0,
                                                    fmin=180.0, max_boost=6.0,
                                                    f_correct_hi=3000.0))
            self.assertEqual(got_fir, fir)
            self.assertEqual((headroom, crest), (2.0, 4.0))
            self.assertEqual(self.win.endpoint_entry.get_text(), "headphone")
            # A field changed by hand stays when the same file is checked
            self.win.nbq_spin.set_value(3)
            self.win._on_meas_toggled()
            self.assertEqual(self.win.nbq_spin.get_value(), 3)
            # With the measurement too, the automatic settings and beta
            self.win.meas_rows[0][0].set_active(True)
            self.assertEqual(self.win._design_options()[1].beta, generate.FirOptions().beta)
            self.assertEqual(self.win.hp_spin.get_value(),
                             generate.auto_bass(generate.load_measurement(
                                 [MEAS, data], verbose=False)).highpass)

    def test_bad_measurement_file_is_skipped(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("2000, 1.0\n4000, 2.0\n")    # no bin at or below 1 kHz
        try:
            self.win.add_measurement(fh.name, checked=True)
            self.assertIsNotNone(self.win.plots["measurement"].spec)
            self.assertTrue(self.win.design_btn.get_sensitive())
            # Unchecked, so that the design does not use it either
            self.assertEqual(self.win.checked_measurements(), [MEAS])
        finally:
            os.unlink(fh.name)

    def test_speaker_card_change_reads_drc(self):
        from sof_eq import devices, prep
        pcms = [devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog"),
                devices.Pcm(1, 0, "USB", "USB Audio", "USB Audio")]
        det = devices.Detection(pcms, [], pcms[0], None, "hw:0,0", None, "", "")
        self.win.detection = det
        self.win._drc_card = 0
        self.win._updating_devices = True
        self.win.speaker_dd.set_model(Gtk.StringList.new(["hda", "usb"]))
        self.win._updating_devices = False
        self.win._set_drc_check(True)
        with mock.patch.object(prep, "get_playback_drc", return_value=None) as get:
            self.win.speaker_dd.set_selected(1)
            self.assertTrue(self._wait(lambda: get.called and not self.win.busy))
        self.assertEqual(get.call_args[0][1], 1)
        self.assertFalse(self.win.drc_check.get_active())
        with mock.patch.object(prep, "get_playback_drc", return_value=True) as get:
            self.win.speaker_dd.set_selected(0)
            self.assertTrue(self._wait(lambda: get.called and not self.win.busy))
        self.assertTrue(self.win.drc_check.get_active())

    def test_detect_without_drc_state(self):
        from sof_eq import devices, prep
        pcms = [devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")]
        det = devices.Detection(pcms, [], pcms[0], None, "hw:0,0", None, "ACME", "LAPTOP-1")
        with mock.patch.object(devices, "detect", return_value=det), \
                mock.patch.object(prep, "get_playback_drc",
                                  side_effect=prep.TargetError("amixer failed")):
            self.win.on_detect()
            self.assertTrue(self._wait(lambda: not self.win.busy))
        self.assertIs(self.win.detection, det)

    def test_target_change_forgets_devices(self):
        from sof_eq import devices
        pcms = [devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")]
        self.win.detection = devices.Detection(pcms, [], pcms[0], None, "hw:0,0", None, "", "")
        self.win._update_buttons()
        self.assertTrue(self.win.pass_btn.get_sensitive())
        self.win.ssh_entry.set_text("root@dut")
        self.assertIsNone(self.win.detection)
        self.assertFalse(self.win.measure_btn.get_sensitive())
        self.assertFalse(self.win.pass_btn.get_sensitive())

    def test_load_css_without_load_from_string(self):
        from sof_eq import gui

        class OldProvider:
            def load_from_data(self, data):
                self.data = data
        p = OldProvider()
        gui.load_css(p, gui.APP_CSS)
        self.assertEqual(p.data, gui.APP_CSS.encode())
        gui.load_css(Gtk.CssProvider(), gui.APP_CSS)

    def test_old_gtk_is_refused(self):
        from sof_eq import gui
        with mock.patch.object(gui.Gtk, "get_minor_version", return_value=8), \
                mock.patch.object(gui, "display_available", return_value=True), \
                mock.patch.object(gui, "SofEqApp") as app, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gui.run_gui(), 1)
        app.assert_not_called()
        self.assertIn("GTK 4.10", out.getvalue())


    def test_stale_mic_probe_is_not_applied(self):
        from sof_eq import devices
        pcms = [devices.Pcm(0, 6, "sofhdadsp", "sof-hda-dsp", "DMIC Raw"),
                devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")]
        det = devices.Detection([], pcms, None, pcms[1], None, "hw:2,0", "", "", "S16_LE", 2)
        self.win.detection = det
        self.win._updating_devices = True
        self.win.mic_dd.set_model(Gtk.StringList.new(["dmic", "umm6"]))
        self.win.mic_dd.set_selected(1)
        self.win._updating_devices = False
        caps = {"hw:0,6": ("S32_LE", 4), "hw:2,0": ("S16_LE", 1)}

        def probe(_target, mic):
            if mic == "hw:0,6":
                # The user selects the other microphone during this probe
                GLib.idle_add(lambda: self.win.mic_dd.set_selected(1) and False)
                time.sleep(0.2)
            return caps[mic]

        with mock.patch.object(devices, "probe_capture", side_effect=probe) as pc:
            self.win.mic_dd.set_selected(0)
            self.assertTrue(self._wait(lambda: pc.call_count == 2 and not self.win.busy))
        self.assertEqual([c.args[1] for c in pc.call_args_list], ["hw:0,6", "hw:2,0"])
        self.assertEqual(self.win.mic_ch_spin.get_value_as_int(), 1)


    def _drc_sweep(self, d):
        w = self.win
        w.page_stack.set_visible_child_name("drc")
        w.dir_entry.set_text(d)
        w.thd_sim_check.set_active(True)
        w.thd_octave_check.set_active(True)
        w.thd_lo_spin.set_value(-24)
        w.thd_step_spin.set_value(6)
        w.on_measure_thd()      # simulated, no confirmation
        self.assertTrue(self._wait(lambda: not w.busy and w.drc_prop is not None))

    def test_drc_page(self):
        from sof_eq.plot import HeatmapSpec
        w = self.win
        self.assertFalse(w.drc_mode())
        w.page_stack.set_visible_child_name("drc")
        self.assertTrue(w.drc_mode())
        self.assertEqual(w.design_btn.get_label(), "Propose DRC")
        self.assertEqual(w.left_stack.get_visible_child_name(), "drc")
        self.assertEqual(w.right_stack.get_visible_child_name(), "drc")
        # Nothing to propose or export yet, no devices to measure
        self.assertFalse(w.design_btn.get_sensitive())
        self.assertFalse(w.export_btn.get_sensitive())
        self.assertFalse(w.measure_btn.get_sensitive())
        w.thd_sim_check.set_active(True)
        self.assertTrue(w.measure_btn.get_sensitive())
        w.page_stack.set_visible_child_name("eq")
        self.assertEqual(w.design_btn.get_label(), "Design EQ")
        self.assertTrue(w.design_btn.get_sensitive())
        with tempfile.TemporaryDirectory() as d:
            self._drc_sweep(d)
            self.assertTrue(os.path.isfile(w.thd_entry.get_text()))
            self.assertIsInstance(w.drc_plots["map"].spec, HeatmapSpec)
            self.assertIsNotNone(w.drc_plots["output"].spec)
            self.assertIsNotNone(w.drc_plots["curves"].spec)
            buf = w.drc_summary_view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("EQ: none", text)
            self.assertIn("Distortion limits", text)
            self.assertIn("input: the programme signal", text)
            self.assertTrue(w.export_btn.get_sensitive())
            # The strict full scale sine input model
            w.drc_input_dd.set_selected(1)
            w.drc_maxred_spin.set_value(0)
            w.on_propose()
            self.assertTrue(self._wait(lambda: not w.busy and w.drc_prop is not None
                                       and w.drc_prop.designs[0].input_model == "sine"))
            buf = w.drc_summary_view.get_buffer()
            self.assertIn("input: a full scale sine",
                          buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
            w.drc_input_dd.set_selected(0)
            # Loading the written measurement proposes again
            path = w.thd_entry.get_text()
            w.drc_prop = None
            w.load_thd(path)
            self.assertTrue(self._wait(lambda: not w.busy and w.drc_prop is not None))
            self.assertEqual(w.thd_id, os.path.basename(path)[4:-4])
            # The default hardware volume control, light compression, a
            # measurement without the volume control keeps the options
            self.assertEqual(w.drc_volume_dd.get_selected(), 0)
            self.assertEqual(w.drc_boost_spin.get_value(), 6.0)
            self.assertEqual(w.drc_maxred_spin.get_value(), 0.0)
            # A measurement of a software volume sets its defaults
            from sof_eq import thd
            res = thd.read_csv(path)
            res.volume = "sw"
            path_sw = thd.save_result(res, d, "sw")[0]
            w.drc_prop = None
            w.load_thd(path_sw)
            self.assertTrue(self._wait(lambda: not w.busy and w.drc_prop is not None))
            self.assertEqual(w.drc_volume_dd.get_selected(), 1)
            self.assertEqual(w.drc_boost_spin.get_value(), 14.0)
            self.assertEqual(w.drc_maxred_spin.get_value(), 24.0)
            buf = w.drc_summary_view.get_buffer()
            self.assertIn("Volume control: software, the PipeWire volume or a DSP gain before "
                          "the DRC (from the measurement)",
                          buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
            w.drc_volume_dd.set_selected(0)
            self.assertEqual(w.drc_boost_spin.get_value(), 6.0)

    def test_drc_with_eq_and_export(self):
        import tarfile
        from sof_eq.target import Target
        w = self.win
        w.vendor_entry.set_text("ACME")
        w.product_entry.set_text("LAPTOP-1")
        w.on_design()
        self.assertTrue(self._wait(lambda: not w.busy and w.design is not None))
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as out, \
                mock.patch.object(Target, "read_file_if_exists", return_value=""):
            self._drc_sweep(d)
            buf = w.drc_summary_view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("EQ: EQ design", text)
            # The speaker response of the EQ design is known
            self.assertIn(f"loudness through the speaker loss {-w.design.loudness_db:.1f} dB",
                          text)
            # The EQ tarball first, the DRC tarball is merged with it
            w._export_to(out, "ACME", "LAPTOP-1", "speaker")
            self.assertTrue(self._wait(lambda: not w.busy))
            w._export_drc_to(out, "ACME", "LAPTOP-1", "speaker")
            self.assertTrue(self._wait(lambda: not w.busy))
            drc_tar = os.path.join(out, "speaker_acme_laptop_1_drc_ucm2.tar.gz")
            with tarfile.open(drc_tar) as tar:
                names = tar.getnames()
                conf = tar.extractfile("product_configs/ACME/LAPTOP-1.conf").read().decode()
            self.assertIn("ipc4/drc/speaker_acme_laptop_1_drc.bin", names)
            self.assertIn("ipc4/eq_iir/speaker_acme_laptop_1_iir.bin", names)
            self.assertIn("# sof-eq speaker EQ begin", conf)
            self.assertIn("# sof-eq speaker DRC begin", conf)
            self.assertTrue(any(n.startswith("drc-") for n in
                                os.listdir(os.path.join(out, "plots"))))
            # The DRC design data repeats the design: the fields and the EQ
            self.assertIn("product_configs/ACME/LAPTOP-1-speaker-drc.csv", names)
            from sof_eq import drc_blob
            with tarfile.open(drc_tar) as tar:
                data = tar.extractfile("product_configs/ACME/LAPTOP-1-speaker-drc.csv").read()
                blobs = [tar.extractfile(f"ipc4/{k}/speaker_acme_laptop_1_{n}.bin").read()
                         for k, n in (("drc", "drc"), ("multiband_drc", "mbdrc"))]
            fn = os.path.join(d, "LAPTOP-1-speaker-drc.csv")
            with open(fn, "wb") as fh:
                fh.write(data)
            margin = w.drc_margin_spin.get_value()
            w.drc_margin_spin.set_value(margin + 2)
            w.drc_notch_check.set_active(not w.drc_notch_check.get_active())
            notch = w.drc_prop.opt.notch
            w.drc_prop = None
            w.load_thd(fn)
            self.assertTrue(self._wait(lambda: not w.busy and w.drc_prop is not None))
            self.assertEqual(w.drc_margin_spin.get_value(), margin)
            self.assertEqual(w.drc_notch_check.get_active(), notch)
            buf = w.drc_summary_view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            self.assertIn("EQ: the response in LAPTOP-1-speaker-drc.csv", text)
            self.assertEqual([drc_blob.design_blob(x) for x in
                              drc_blob.output_designs(w.drc_prop)], blobs)
            # A new EQ design replaces the EQ of the design data
            w.page_stack.set_visible_child_name("eq")
            w.on_design()
            self.assertTrue(self._wait(lambda: not w.busy and w.design is not None
                                       and w._drc_stored_design != id(w.design)))
            w.page_stack.set_visible_child_name("drc")
            w.drc_prop = None
            w.on_propose()
            self.assertTrue(self._wait(lambda: not w.busy and w.drc_prop is not None))
            buf = w.drc_summary_view.get_buffer()
            self.assertIn("EQ: EQ design",
                          buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
            # Changed options are not exported with the old proposal
            w.drc_margin_spin.set_value(w.drc_margin_spin.get_value() + 1)
            os.remove(drc_tar)
            w.on_export_drc()
            self.assertFalse(os.path.exists(drc_tar))


if __name__ == "__main__":
    unittest.main()
