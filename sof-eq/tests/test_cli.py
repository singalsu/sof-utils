# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the sof-eq command line interface."""

import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq.cli import main  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


class TestCli(unittest.TestCase):
    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main([]), 0)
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
