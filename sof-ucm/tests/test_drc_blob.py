# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for the SOF DRC blob decoder."""

import math
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from sof_ucm.drc_blob import (  # noqa: E402
    DRC_PARAM_FIELDS,
    DRC_PAYLOAD_BYTES,
    DrcBlob,
    decode_drc_blob,
    static_curve_db,
)
from sof_ucm.eq_blob import SOF_ABI_MAGIC, EqBlobError  # noqa: E402

FS = 48000


def _db2mag(db):
    return 10.0 ** (db / 20.0)


def _knee_curve(lt, x, k):
    return x if x < lt else lt + (1.0 - math.exp(-k * (x - lt))) / k


def _k_at_slope(db_thr, db_knee, lt, slope):
    """Port of k_at_slope() in sof_drc_gen_coefs.m."""
    x = _db2mag(db_thr + db_knee)
    min_k, max_k, k = 0.1, 10000.0, 5.0
    for _ in range(15):
        x2 = x * 1.001
        s = ((20 * math.log10(_knee_curve(lt, x2, k)) - 20 * math.log10(_knee_curve(lt, x, k)))
             / (20 * math.log10(x2) - 20 * math.log10(x)))
        if s < slope:
            max_k = k
        else:
            min_k = k
        k = math.sqrt(min_k * max_k)
    return k


def make_drc_payload(enabled=1, threshold=-30.0, knee=20.0, ratio=10.0, post_gain=3.0,
                     attack=0.003, release=0.25, pre_delay=0.006,
                     release_zone=(0.09, 0.16, 0.42, 0.98), release_spacing=5):
    """Port of sof_drc_gen_coefs.m + sof_drc_generate_config.m (payload words)."""
    lt = _db2mag(threshold)
    slope = 1.0 / ratio
    k = _k_at_slope(threshold, knee, lt, slope)
    kt = _db2mag(threshold + knee)
    ratio_base = _knee_curve(lt, kt, k) * kt ** (-slope)
    master = _db2mag(post_gain) * (1.0 / ratio_base) ** 0.6
    y = [z * release * FS for z in release_zone]
    m = (
        (0.9999999999999998, 1.8432219684323923e-16, -1.9373394351676423e-16, 8.824516011816245e-18),
        (-1.5788320352845888, 2.3305837032074286, -0.9141194204840429, 0.1623677525612032),
        (0.5334142869106424, -1.272736789213631, 0.9258856042207512, -0.18656310191776226),
        (0.08783463138207234, -0.1694162967925622, 0.08588057951595272, -0.00429891410546283),
        (-0.042416883008123074, 0.1115693827987602, -0.09764676325265872, 0.028494263462021576),
    )
    ka = [sum(c * v for c, v in zip(row, y)) for row in m]
    sat_frames = 0.0025 * FS
    vals = {
        "enabled": enabled, "db_threshold": threshold, "db_knee": knee, "ratio": ratio,
        "pre_delay_time": pre_delay, "linear_threshold": lt, "slope": slope, "K": k,
        "knee_alpha": lt + 1.0 / k, "knee_beta": -math.exp(k * lt) / k, "knee_threshold": kt,
        "ratio_base": ratio_base, "master_linear_gain": master,
        "one_over_attack_frames": 1.0 / (max(0.001, attack) * FS),
        "sat_release_frames_inv_neg": -1.0 / sat_frames,
        "sat_release_rate_at_neg_two_db": _db2mag(2.0 / sat_frames) - 1.0,
        "kSpacingDb": release_spacing,
        "kA": ka[0], "kB": ka[1], "kC": ka[2], "kD": ka[3], "kE": ka[4],
    }
    words = [DRC_PAYLOAD_BYTES, 0, 0, 0, 0]
    for name, frac in DRC_PARAM_FIELDS:
        v = vals[name]
        words.append(int(v) if frac is None else int(round(v * (1 << frac))))
    return words


def wrap(payload):
    hdr = [SOF_ABI_MAGIC, 0, 4 * len(payload), 0x0301A000, 0, 0, 0, 0]
    words = hdr + payload
    words = [3, 4 * len(words)] + words
    return struct.pack(f"<{len(words)}I", *[w & 0xFFFFFFFF for w in words])


class TestDrcBlob(unittest.TestCase):
    def test_decode_recovers_tune_parameters(self):
        d = decode_drc_blob(wrap(make_drc_payload()))
        self.assertIsInstance(d, DrcBlob)
        self.assertTrue(d.enabled)
        self.assertAlmostEqual(d.db_threshold, -30.0, places=5)
        self.assertAlmostEqual(d.db_knee, 20.0, places=5)
        self.assertAlmostEqual(d.ratio, 10.0, places=5)
        # Same master gain as the Octave tune gives for speaker_default
        self.assertAlmostEqual(d.master_gain_db, 13.705, places=2)
        self.assertAlmostEqual(d.post_gain_db, 3.0, places=2)
        self.assertAlmostEqual(d.attack_ms(), 3.0, places=2)
        self.assertAlmostEqual(d.attack_ms(16000), 9.0, places=2)
        self.assertAlmostEqual(d.pre_delay_time, 0.006, places=6)
        for got, want in zip(d.release_zone_ms(), (22.5, 40.0, 105.0, 245.0)):
            self.assertAlmostEqual(got, want, delta=0.2)

    def test_static_curve_shape(self):
        d = decode_drc_blob(wrap(make_drc_payload()))
        # Below the threshold: 1:1 slope offset by the master gain
        lo = static_curve_db(d, [-80.0, -50.0])
        self.assertAlmostEqual(lo[0] - (-80.0), d.master_gain_db, places=3)
        self.assertAlmostEqual(lo[1] - lo[0], 30.0, places=3)
        # Above the knee: slope 1 / ratio
        hi = static_curve_db(d, [-6.0, 0.0])
        self.assertAlmostEqual((hi[1] - hi[0]) / 6.0, 0.1, places=2)
        # Continuous through the knee end
        e = d.db_threshold + d.db_knee
        a, b = static_curve_db(d, [e - 0.01, e + 0.01])
        self.assertLess(abs(b - a), 0.05)

    def test_disabled_is_pass_through(self):
        d = decode_drc_blob(wrap(make_drc_payload(enabled=0)))
        self.assertFalse(d.enabled)
        self.assertEqual(static_curve_db(d, [-40.0, -3.0]), [-40.0, -3.0])

    def test_other_payload_raises(self):
        # E.g. a multiband DRC blob in a control whose name contains DRC
        p = make_drc_payload()
        with self.assertRaises(EqBlobError):
            decode_drc_blob(wrap(p + [0] * 40))
        bad = list(p)
        bad[0] += 4
        with self.assertRaises(EqBlobError):
            decode_drc_blob(wrap(bad))
        bad = list(p)
        bad[1] = 1
        with self.assertRaises(EqBlobError):
            decode_drc_blob(wrap(bad))


if __name__ == "__main__":
    unittest.main()
