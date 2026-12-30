# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the heard loudness change of an EQ through the speaker."""

import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq import generate, loudness  # noqa: E402
from sof_eq.levy_sm import LevySmOptions  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
F = np.geomspace(20.0, 20000.0, 300)


class TestLoudness(unittest.TestCase):
    def test_k_weighting(self):
        # The head shelf, about +4 dB at high frequencies, and the RLB
        # high-pass, about 0 dB at 1 kHz
        k = loudness.k_weight_db([30.0, 1000.0, 10000.0])
        self.assertLess(k[0], -1.0)
        self.assertAlmostEqual(k[1], 0.7, delta=0.3)
        self.assertAlmostEqual(k[2], 4.0, delta=0.3)

    def test_flat_eq_is_its_gain(self):
        spk = np.zeros(F.size)
        self.assertAlmostEqual(loudness.speaker_loudness_change_db(F, spk, F, spk - 6.0), -6.0)

    def test_unplayed_bass_boost_is_not_heard(self):
        # A speaker without bass does not play the bass boost
        spk = np.where(F < 200.0, -80.0, 0.0)
        eq = np.where(F < 150.0, 12.0, 0.0)
        self.assertAlmostEqual(loudness.speaker_loudness_change_db(F, spk, F, eq), 0.0,
                               places=2)
        # Through a flat speaker it is heard
        self.assertGreater(loudness.speaker_loudness_change_db(F, 0 * F, F, eq), 1.0)

    def test_simpler_eq_is_louder(self):
        # The programme RMS change is about -6 dB for every EQ, the heard
        # loudness follows the EQ: less bass boost and fewer biquads leave
        # more of the mid band
        meas = generate.load_measurement(os.path.join(DATA, "mls_synthetic_speaker.txt"),
                                         verbose=False)
        full = generate.design_blobs(meas, LevySmOptions(max_boost=12), verbose=False,
                                     headroom_db=0)
        simple = generate.design_blobs(meas, LevySmOptions(n_bq=1, max_boost=6), verbose=False,
                                       headroom_db=0)
        rms = [r.clip.out_rms_db - r.clip.in_rms_db for r in (full, simple)]
        self.assertLess(abs(rms[0] - rms[1]), 1.0)
        self.assertGreater(simple.loudness_db - full.loudness_db, 3.0)
        self.assertGreater(simple.gain_1k_db - full.gain_1k_db, 3.0)
        self.assertIn("loudness change", "\n".join(generate.loudness_summary(full)))


if __name__ == "__main__":
    unittest.main()
