# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the sof-eq command line interface."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq.cli import main  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def _done(rc=0, out=b"", err=b""):
    import subprocess
    return subprocess.CompletedProcess([], rc, out, err)


class TestCli(unittest.TestCase):
    def test_dry_run_exit_status(self):
        from sof_eq import devices
        from sof_eq.target import Target
        pcm = devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")
        mic = devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")
        with tempfile.TemporaryDirectory() as d:
            for spk, umm, rc in ((pcm, mic, 0), (None, None, 1)):
                with mock.patch.object(Target, "run", return_value=_done()), \
                        mock.patch.object(devices, "pick_speaker", return_value=spk), \
                        mock.patch.object(devices, "pick_mic", return_value=umm), \
                        mock.patch.object(devices, "dmi", return_value=("ACME", "LAPTOP-1")), \
                        mock.patch.object(devices, "probe_capture", return_value=("S16_LE", 1)), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["measure", "--dry-run", "--dir", d]), rc)

    def test_unsupported_capture_format(self):
        from sof_eq import devices
        from sof_eq.target import Target
        pcm = devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")
        mic = devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Target, "run", return_value=_done()) as run, \
                mock.patch.object(devices, "pick_speaker", return_value=pcm), \
                mock.patch.object(devices, "pick_mic", return_value=mic), \
                mock.patch.object(devices, "dmi", return_value=("ACME", "LAPTOP-1")), \
                mock.patch.object(devices, "probe_capture", return_value=(None, 2)), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["measure", "--dry-run", "--dir", d]), 1)
        self.assertIn("use --rec-fmt", err.getvalue())
        # The device lists are read in the C locale
        self.assertEqual(run.call_args_list[0][0][0], ["env", "LC_ALL=C", "aplay", "-l"])

    def test_pcm_list_failure(self):
        from sof_eq import devices
        from sof_eq.target import Target, TargetError
        # An SSH failure is an error, not an empty list
        with mock.patch.object(Target, "run",
                               return_value=_done(255, err=b"ssh: connect to host dut: refused")):
            with self.assertRaisesRegex(TargetError, "refused"):
                devices.list_pcms(Target("dut"), "aplay")
        # No sound cards is an empty list
        with mock.patch.object(Target, "run", return_value=_done(
                1, err=b"aplay: device_list:277: no soundcards found...")):
            self.assertEqual(devices.list_pcms(Target(), "aplay"), [])
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Target, "run", return_value=_done(127, err=b"aplay: not found")), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["measure", "--dry-run", "--dir", d]), 1)
        self.assertIn("aplay: not found", err.getvalue())

    def test_gui_without_pygobject(self):
        with mock.patch.dict(sys.modules, {"sof_eq.gui": None}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["gui"]), 1)
        self.assertIn("needs PyGObject", err.getvalue())

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as cm:
                main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("design", out.getvalue())

    def test_default_starts_gui(self):
        try:
            from sof_eq import gui
        except (ImportError, ValueError):
            self.skipTest("GTK4 PyGObject is not available")
        with mock.patch.object(gui, "display_available", return_value=True), \
                mock.patch.object(gui, "run_gui", return_value=0) as run:
            self.assertEqual(main([]), 0)
        run.assert_called_once_with()

    def test_default_without_display_shows_help(self):
        try:
            from sof_eq import gui
        except (ImportError, ValueError):
            gui = None
        with contextlib.redirect_stdout(io.StringIO()) as out:
            if gui is None:
                self.assertEqual(main([]), 0)
            else:
                with mock.patch.object(gui, "display_available", return_value=False), \
                        mock.patch.object(gui, "run_gui") as run:
                    self.assertEqual(main([]), 0)
                run.assert_not_called()
        self.assertIn("design", out.getvalue())

    def test_selftest_command(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["selftest"]), 0)

    def test_design_command(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                       "--plots", os.path.join(d, "plots"),
                       os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))
            conf = os.path.join(d, "product_configs", "ACME", "LAPTOP-1.conf")
            self.assertTrue(os.path.isfile(conf))
            self.assertEqual(len(os.listdir(os.path.join(d, "plots"))), 4)


if __name__ == "__main__":
    unittest.main()
