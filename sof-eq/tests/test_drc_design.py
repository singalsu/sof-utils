# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the DRC and multiband DRC design from distortion limits."""

import contextlib
import io
import math
import os
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq import drc_design as dd  # noqa: E402
from sof_eq import thd  # noqa: E402
from sof_eq.cli import main  # noqa: E402
from sof_eq.target import Target  # noqa: E402

# The full scale sine input model without the gain reduction limit, the
# strict worst case whose outputs the tests check exactly
SINE = dict(input_model="sine", max_reduction_db=0.0)


def limits_result(limits):
    """A ThdResult whose limits are ``limits`` {freq: level or None}, None
    for a frequency that is clean at 0 dBFS."""
    levels = [-30.0 + 3 * i for i in range(11)]
    pts = []
    for f, lim in limits.items():
        for lv in levels:
            if lim is not None and lv > lim:
                pts.append(thd.ThdPoint(f, lv, thd.FAIL, 0.1, 0.1))
                break
            pts.append(thd.ThdPoint(f, lv, thd.PASS, 0.01, 0.01))
    return thd.ThdResult(list(limits), levels, 3.0, "thdn", pts)


class TestDrcCurve(unittest.TestCase):
    def test_static_curve(self):
        c = dd.DrcCoefs.compute(-30.0, 20.0, 10.0, 0.0)
        # Linear under the threshold, continuous at the knee ends
        self.assertAlmostEqual(c.curve(0.01), 0.01)
        for x in (c.linear_threshold, c.knee_threshold):
            self.assertAlmostEqual(c.curve(x * 0.999999), c.curve(x * 1.000001), places=6)
        # The ratio over the knee
        slope = (c.output_db(0.0) - c.output_db(-6.0)) / 6.0
        self.assertAlmostEqual(slope, 0.1, places=3)
        # The automatic make-up gain
        self.assertAlmostEqual(20 * math.log10(c.master_linear_gain),
                               dd.make_up_db(c.ratio_base), places=9)
        x = np.array([0.001, 0.05, 0.5, 1.0])
        np.testing.assert_allclose(c.gain_array(x), [c.gain(v) for v in x])

    def test_band_coefs_boost(self):
        c = dd.band_coefs(-20.0, 10.0, 10.0, 6.0)
        self.assertAlmostEqual(20 * math.log10(c.master_linear_gain), 6.0, places=9)
        self.assertAlmostEqual(c.output_db(-50.0), -44.0, places=6)

    def test_solve_threshold(self):
        for target, boost in ((-20.0, 0.0), (-6.0, 0.0), (-3.0, 6.0), (-25.0, 3.0)):
            t = dd.solve_threshold(target, 10.0, 10.0, boost)
            c = dd.band_coefs(t, 10.0, 10.0, boost)
            self.assertAlmostEqual(c.output_db(0.0), target, places=4)
        self.assertIsNone(dd.solve_threshold(0.0, 10.0, 10.0, 0.0))


class TestCrossover(unittest.TestCase):
    def test_band_sum(self):
        f = np.geomspace(20, 20000, 200)
        for xo in ([1000.0], [300.0, 3000.0]):
            m = dd.band_mags(f, xo)
            # LR4 bands sum to unity magnitude
            np.testing.assert_allclose(np.sum(m, axis=0), 1.0, atol=1e-9)
        m = dd.band_mags(f, [1000.0])
        k = np.argmin(abs(f - 1000))
        self.assertAlmostEqual(m[0][k], 0.5, delta=0.02)
        m4 = dd.band_mags(f, [200.0, 1000.0, 5000.0])
        self.assertEqual(m4.shape, (4, f.size))
        self.assertTrue(np.all(np.sum(m4, axis=0) <= 1.0 + 1e-9))
        self.assertGreater(m4[0][0], 0.99)
        self.assertGreater(m4[3][-1], 0.99)


class TestDesign(unittest.TestCase):
    def setUp(self):
        freqs = thd.band_freqs(100, 10000)
        self.limits = {f: (-18.0 if f < 400 else None) for f in freqs}

    def test_segments(self):
        freqs = thd.band_freqs(100, 10000)
        levels = [-20.0 if f < 400 else 0.0 for f in freqs]
        xo = dd._segments(levels, freqs, 2)
        self.assertEqual(len(xo), 1)
        self.assertAlmostEqual(xo[0], math.sqrt(315 * 400))
        # The crossovers of three bands at least an octave apart
        xo = dd._segments(levels, freqs, 3)
        self.assertGreaterEqual(xo[1] / xo[0], dd.MIN_XOVER_RATIO * 0.999)

    def test_bass_limited_speaker(self):
        prop = dd.propose(limits_result(self.limits), dd.DesignOptions(**SINE, boost_db=0.0))
        self.assertTrue(prop.limited)
        by_n = {d.num_bands: d for d in prop.designs}
        for d in prop.designs:
            self.assertLessEqual(d.excess_db, 0.05)
        # A single band DRC limits everything to the bass limit, 1 % at -18
        # and 10 % at -15 dBFS cross 3 % at log10(3) of the step
        lim = -18.0 + 3 * math.log10(3) - dd.DEFAULT_MARGIN_DB
        self.assertAlmostEqual(float(np.max(by_n[1].output_db)), lim, delta=0.06)
        self.assertGreater(by_n[1].unused_db, 10)
        # Two bands do much better, the low band limits and the high band
        # is almost unlimited
        two = by_n[2]
        self.assertLess(two.unused_db, 3.0)
        self.assertLess(two.bands[0].target_db, -15.0)
        self.assertGreater(two.bands[1].target_db, -0.5)
        self.assertTrue(200 < two.crossovers[0] < 800)
        self.assertEqual(prop.recommended.num_bands, 2)

    def test_selected_bands(self):
        prop = dd.propose(limits_result(self.limits), dd.DesignOptions(**SINE), bands=3)
        self.assertEqual(prop.recommended.num_bands, 3)
        self.assertTrue(prop.selected)
        self.assertIn("<- selected", "\n".join(dd.report(prop)))

    def test_boost(self):
        opt = dd.DesignOptions(**SINE, boost_db=6.0)
        prop = dd.propose(limits_result(self.limits), opt, bands=2)
        d = prop.recommended
        self.assertLessEqual(d.excess_db, 0.05)
        # The quiet signals get the boost in every band, the high band
        # compresses so that the full scale output stays under 0 dBFS
        for b in d.bands:
            self.assertTrue(b.enabled)
            self.assertAlmostEqual(b.coefs().output_db(-60.0), -54.0, places=3)
        self.assertLessEqual(float(np.max(d.output_db)), 0.05)

    def test_no_limits(self):
        res = limits_result({f: None for f in thd.band_freqs(100, 10000)})
        prop = dd.propose(res, dd.DesignOptions(**SINE, boost_db=0.0))
        self.assertFalse(prop.limited)
        self.assertEqual(prop.recommended.num_bands, 1)
        self.assertFalse(prop.recommended.bands[0].enabled)
        self.assertIn("needs no limiting", "\n".join(dd.report(prop)))
        # The default boost compresses to keep the full scale output at 0 dBFS
        d = dd.propose(res, dd.DesignOptions(**SINE, boost_db=10.0), bands=1).recommended
        c = d.bands[0].coefs()
        self.assertAlmostEqual(c.output_db(-60.0), -50.0, places=3)
        self.assertLessEqual(c.output_db(0.0), 1e-4)
        self.assertLessEqual(d.excess_db, 0.05)

    def test_allowed_levels(self):
        res = limits_result({100.0: -40.0, 1000.0: -9.5, 4000.0: None})
        res.points.append(thd.ThdPoint(8000.0, -30.0, thd.NO_TONE))
        res.freqs.append(8000.0)
        freqs, levels, notes = dd.allowed_levels(res, 1.0)
        self.assertEqual(freqs, [100.0, 1000.0, 4000.0])
        self.assertEqual(levels[0], -34.0)     # below range: 3 dB under -30, margin
        self.assertLess(levels[1], -9.0)
        self.assertEqual(levels[2], 0.0)
        self.assertEqual(len(notes), 2)


class TestProgrammeInput(unittest.TestCase):
    """The programme signal input model and the gain reduction limit."""

    BASS = {100.0: -21.0, 200.0: -21.0, 400.0: -12.0, 800.0: None, 1600.0: None,
            3150.0: None, 6300.0: None}

    @staticmethod
    def full_scale_gain(d):
        """Gain of the single band DRC at a full scale input."""
        return float(20 * np.log10(d.bands[0].coefs().gain(1.0)))

    def test_ceiling_over_the_sine_model(self):
        # Music does not put full scale into one 1/3 octave: the full band
        # DRC is limited much less than for a full scale sine
        res = limits_result(self.BASS)
        opt = dict(boost_db=0.0, max_reduction_db=0.0)
        prog = dd.propose(res, dd.DesignOptions(**opt), bands=1).recommended
        sine = dd.propose(res, dd.DesignOptions(input_model="sine", **opt),
                          bands=1).recommended
        self.assertEqual((prog.input_model, sine.input_model), ("programme", "sine"))
        self.assertGreater(self.full_scale_gain(prog), self.full_scale_gain(sine) + 5.0)
        self.assertLessEqual(prog.excess_db, 0.05)
        # The band peaks of the programme signal are under full scale
        self.assertLess(float(np.max(prog.input_db)), -5.0)

    def test_no_clipping_without_limits(self):
        # Clean at full scale everywhere, the boost is limited to full scale
        res = limits_result({f: None for f in self.BASS})
        d = dd.propose(res, dd.DesignOptions(boost_db=10.0), bands=1).recommended
        self.assertLessEqual(self.full_scale_gain(d), 0.05)
        self.assertAlmostEqual(d.reductions_db[0], 10.0, delta=0.1)
        two = dd.propose(res, dd.DesignOptions(boost_db=10.0), bands=2).recommended
        pin = dd.DesignOptions().programme()
        peak = sum(10 ** ((pin.detector_db(two.crossovers, b) + two.boost_db
                           - two.reductions_db[b]) / 20) for b in range(2))
        self.assertLessEqual(20 * math.log10(peak), 0.06)

    def test_gain_reduction_limit_lowers_the_boost(self):
        res = limits_result({f: -27.0 for f in self.BASS})
        d = dd.propose(res, dd.DesignOptions(boost_db=10.0, max_reduction_db=18.0),
                       bands=1).recommended
        self.assertLessEqual(d.max_reduction_db, 18.1)
        self.assertLess(d.boost_db, 10.0)
        self.assertEqual(d.boost_wanted_db, 10.0)
        self.assertIn("the boost is lowered from +10.0 dB", "\n".join(dd.describe(d)))
        # The output limit is the same, the boost only is lower
        free = dd.propose(res, dd.DesignOptions(boost_db=10.0, max_reduction_db=0.0),
                          bands=1).recommended
        self.assertGreater(free.max_reduction_db, 19.0)
        self.assertEqual(free.boost_db, 10.0)
        self.assertAlmostEqual(self.full_scale_gain(d), self.full_scale_gain(free), delta=0.2)
        # A limit that the boost cannot keep is told
        tight = dd.propose(res, dd.DesignOptions(boost_db=10.0, max_reduction_db=8.0),
                           bands=1).recommended
        self.assertEqual(tight.boost_db, 0.0)
        self.assertIn("over the 8 dB limit even without a boost", "\n".join(dd.describe(tight)))

    def test_volume_presets(self):
        # Light compression for a volume after the DRC, more boost and
        # compression at full scale for a volume before it
        self.assertEqual(dd.DEFAULT_VOLUME, "hw")
        hw, sw = dd.VOLUME_PRESETS["hw"], dd.VOLUME_PRESETS["sw"]
        self.assertLess(hw[0], sw[0])
        self.assertLess(hw[1], sw[1])
        self.assertEqual((dd.DEFAULT_BOOST_DB, dd.DEFAULT_MAX_REDUCTION_DB), hw)


class TestCli(unittest.TestCase):
    def test_drc_command(self):
        cfg = thd.ThdConfig("", "", freqs=thd.band_freqs(100, 10000, 1), simulate=True)
        res = thd.measure_thd(Target(), cfg, log=lambda s: None)
        with tempfile.TemporaryDirectory() as d:
            csv = thd.save_result(res, d, "sim")[0]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--plots", d]), 0)
            names = sorted(n for n in os.listdir(d) if n.startswith("drc-"))
        self.assertEqual(names, ["drc-sim-bands.png", "drc-sim-curves.png",
                                 "drc-sim-output.png"])
        self.assertIn("<- recommended", out.getvalue())
        self.assertIn("Distortion limits of sim", out.getvalue())

    def test_drc_bad_options(self):
        with tempfile.TemporaryDirectory() as d:
            res = limits_result({125.0: -12.0, 1000.0: None})
            csv = thd.save_result(res, d, "x")[0]
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["drc", csv, "--ratio", "0.5"]), 2)


if __name__ == "__main__":
    unittest.main()


def with_response(res, resp_db):
    """Set the captured fundamental of every point to the played level and
    the response ``resp_db`` {freq: dB} of its frequency."""
    for p in res.points:
        p.fund_db = p.level_db + resp_db.get(p.freq, 0.0) - 10.0
    return res


class TestRangeAndNotch(unittest.TestCase):
    def setUp(self):
        self.freqs = thd.band_freqs(100, 10000)
        # Bass limited at -18 dBFS, a narrow dip at 1 kHz to -24 dBFS
        lim = {f: (-18.0 if f < 400 else (-24.0 if f == 1000 else None)) for f in self.freqs}
        self.res = limits_result(lim)

    def test_response(self):
        res = with_response(self.res, {100.0: -45.0, 125.0: -38.0, 10000.0: -42.0})
        resp = thd.response_db(res)
        self.assertAlmostEqual(resp[1000.0], 0.0)
        self.assertAlmostEqual(resp[100.0], -45.0)
        ignored, notes = dd.ignored_freqs(res, 40.0)
        self.assertEqual(ignored, [100.0, 10000.0])
        self.assertIn("-45 dB at 100 Hz", notes[0])
        self.assertEqual(dd.ignored_freqs(res, 0.0), ([], []))
        freqs, _levels, _notes = dd.allowed_levels(res, 1.0, 40.0)
        self.assertNotIn(100.0, freqs)
        self.assertIn(125.0, freqs)

    def test_find_notches(self):
        freqs = [100.0, 200.0, 400.0, 800.0, 1600.0, 3200.0]
        n = dd.find_notches(freqs, [-10.0, -10.0, -22.0, -8.0, 0.0, 0.0])
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0].freq, 400.0)
        self.assertAlmostEqual(n[0].gain_db, -12.0)     # 12 dB under the lower neighbor
        self.assertEqual(dd.find_notches(freqs, [-10.0, -12.0, -14.0, -8.0, 0.0, 0.0]), [])
        # A plateau or an edge is not a notch
        self.assertEqual(dd.find_notches(freqs, [-30.0, -20.0, -20.0, -20.0, 0.0, 0.0]), [])

    def test_notch_response(self):
        n = dd.Notch(500.0, -9.0, 4.0)
        r = n.response_db([500.0, 50.0, 5000.0])
        self.assertAlmostEqual(r[0], -9.0, places=6)
        self.assertGreater(r[1], -0.2)
        self.assertGreater(r[2], -0.2)

    def test_design_with_notch(self):
        opt = dd.DesignOptions(**SINE, boost_db=0.0)
        plain = dd.propose(self.res, dd.DesignOptions(**SINE, boost_db=0.0, notch=False), bands=2)
        prop = dd.propose(self.res, opt, bands=2)
        d = prop.recommended
        self.assertEqual([n.freq for n in d.notches], [1000.0])
        self.assertEqual(prop.designs[0].notches, [])    # the DRC has no notch filter
        self.assertLessEqual(d.excess_db, 0.05)
        # Without the notch the dip pulls its band down to its level
        lo_plain = plain.recommended.bands[0].target_db
        self.assertLess(lo_plain, -24.0)
        self.assertGreater(d.bands[0].target_db, lo_plain + 6.0)
        self.assertLess(d.unused_db, plain.recommended.unused_db)
        self.assertIn("notch 1000 Hz", "\n".join(dd.describe(d)))
