# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the sof-eq GTK4 user interface, skipped without a display."""

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
MEAS = os.path.join(DATA, "mls_lenovo_21ajs29m0q.txt")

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
        self.assertTrue(self.win.design_btn.get_sensitive())
        self.assertFalse(self.win.export_btn.get_sensitive())
        self.assertFalse(self.win.measure_btn.get_sensitive())

    def test_design_and_export(self):
        self.win.on_design()
        self.assertTrue(self._wait(lambda: not self.win.busy and self.win.design is not None))
        self.assertIsNotNone(self.win.plots["equalized"].spec)
        self.assertTrue(self.win.export_btn.get_sensitive())
        buf = self.win.summary_view.get_buffer()
        self.assertIn("Programme noise",
                      buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False))
        with tempfile.TemporaryDirectory() as d:
            self.win._export_to(d, "LENOVO", "21AJS29M0Q", "speaker",
                                "speaker_lenovo_21ajs29m0q")
            self.assertTrue(self._wait(lambda: not self.win.busy))
            conf = os.path.join(d, "product_configs", "LENOVO", "21AJS29M0Q.conf")
            self.assertTrue(os.path.isfile(conf))
            self.assertEqual(len(os.listdir(os.path.join(d, "plots"))), 4)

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


if __name__ == "__main__":
    unittest.main()
