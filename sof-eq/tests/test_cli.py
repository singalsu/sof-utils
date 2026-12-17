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


class TestCli(unittest.TestCase):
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
            rc = main(["design", "--vendor", "LENOVO", "--product", "21AJS29M0Q", "--out", d,
                       "--plots", os.path.join(d, "plots"),
                       os.path.join(DATA, "mls_lenovo_21ajs29m0q.txt")])
            self.assertIn(rc, (0, 1))
            conf = os.path.join(d, "product_configs", "LENOVO", "21AJS29M0Q.conf")
            self.assertTrue(os.path.isfile(conf))
            self.assertEqual(len(os.listdir(os.path.join(d, "plots"))), 4)


if __name__ == "__main__":
    unittest.main()
