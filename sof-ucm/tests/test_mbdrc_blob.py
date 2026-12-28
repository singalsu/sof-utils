# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for the SOF multiband DRC blob decoder and plot setup."""

import math
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from test_drc_blob import make_drc_payload, wrap  # noqa: E402

from sof_ucm.drc_blob import DRC_HDR_WORDS  # noqa: E402
from sof_ucm.eq_blob import EqBlobError, magnitude_db, name_tags  # noqa: E402
from sof_ucm.mbdrc_blob import (  # noqa: E402
    MbdrcBlob,
    band_responses,
    crossover_freqs,
    decode_mbdrc,
    decode_mbdrc_blob,
    is_mbdrc_payload,
)
from sof_ucm.sof_blob import blob_kind_from_name, decode_sof_blob  # noqa: E402

FS = 48000
Q30 = float(1 << 30)


def butter2(fc, highpass):
    """Second order Butterworth biquad (bilinear transform): b, [1, a1, a2]."""
    k = math.tan(math.pi * fc / FS)
    norm = 1.0 / (1.0 + math.sqrt(2.0) * k + k * k)
    if highpass:
        b = [norm, -2.0 * norm, norm]
    else:
        b = [k * k * norm, 2.0 * k * k * norm, k * k * norm]
    a = [1.0, 2.0 * (k * k - 1.0) * norm, (1.0 - math.sqrt(2.0) * k + k * k) * norm]
    return b, a


def biquad_words(b, a):
    """struct sof_eq_iir_biquad: a2, a1, b2, b1, b0 (Q2.30, a negated), shift, gain."""
    if max(abs(v) for v in b + a[1:]) >= 2.0:
        raise ValueError("biquad coefficient out of the Q2.30 range")
    return [int(round(-a[2] * Q30)), int(round(-a[1] * Q30)),
            int(round(b[2] * Q30)), int(round(b[1] * Q30)), int(round(b[0] * Q30)), 0, 16384]


def high_shelf(f0, gain_db):
    """RBJ audio EQ cookbook high shelf biquad (S = 1): b, [1, a1, a2]."""
    amp = 10.0 ** (gain_db / 40.0)
    w = 2.0 * math.pi * f0 / FS
    alpha = math.sin(w) / 2.0 * math.sqrt(2.0)
    c = math.cos(w)
    sa = 2.0 * math.sqrt(amp) * alpha
    a0 = (amp + 1) - (amp - 1) * c + sa
    b = [amp * ((amp + 1) + (amp - 1) * c + sa) / a0,
         -2.0 * amp * ((amp - 1) + (amp + 1) * c) / a0,
         amp * ((amp + 1) + (amp - 1) * c - sa) / a0]
    a = [1.0, 2.0 * ((amp - 1) - (amp + 1) * c) / a0, ((amp + 1) - (amp - 1) * c - sa) / a0]
    return b, a


PASS = biquad_words([1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
ZERO = [0] * 7


def crossover_words(fcs):
    """Crossover LR4 biquads like sof_crossover_gen_quant_coefs.m, low passes
    at even and high passes at odd indices, unused entries zero."""
    if len(fcs) == 1:
        pairs = [fcs[0]]
    elif len(fcs) == 2:
        # LP0/HP0 split low, LP1/HP1 the phase aligning all-pass, LP2/HP2 split mid/high
        pairs = [fcs[0], fcs[1], fcs[1]]
    else:
        # LP1/HP1 split the middle, LP0/HP0 the low and LP2/HP2 the high half
        pairs = [fcs[0], fcs[1], fcs[2]]
    words = []
    for fc in pairs:
        words += biquad_words(*butter2(fc, False)) + biquad_words(*butter2(fc, True))
    return words + ZERO * (6 - 2 * len(pairs))


def make_mbdrc_payload(fcs=(2000.0, 8000.0), emp=1, drc_args=None, emp_coef=None, deemp_coef=None):
    nb = len(fcs) + 1
    drc_args = drc_args or [{} for _ in range(nb)]
    words = [0, nb, emp] + [0] * 8 + (emp_coef or PASS * 2) + (deemp_coef or PASS * 2)
    words += crossover_words(fcs)
    for a in drc_args:
        words += make_drc_payload(**a)[DRC_HDR_WORDS:]
    words[0] = 4 * len(words)
    return [w & 0xFFFFFFFF for w in words]


def band_db(blob, f):
    return [magnitude_db([h[0]])[0] for h in band_responses(blob, [f], FS)]


class TestMbdrcDecode(unittest.TestCase):
    def test_decode_header_and_bands(self):
        p = make_mbdrc_payload(drc_args=[{"threshold": -40.0}, {}, {"ratio": 4.0, "enabled": 0}])
        self.assertTrue(is_mbdrc_payload(p))
        b = decode_mbdrc_blob(wrap(p))
        self.assertIsInstance(b, MbdrcBlob)
        self.assertEqual((b.size, b.num_bands, b.enable_emp_deemp), (4 * len(p), 3, True))
        self.assertEqual(len(b.drc), 3)
        self.assertAlmostEqual(b.drc[0].db_threshold, -40.0, places=4)
        self.assertAlmostEqual(b.drc[2].ratio, 4.0, places=4)
        self.assertFalse(b.drc[2].enabled)
        self.assertEqual(b.band_name(1), "band 1 (mid)")

    def test_two_way_bands(self):
        b = decode_mbdrc(make_mbdrc_payload(fcs=(1000.0,)))
        lo, hi = band_db(b, 1000.0)
        self.assertAlmostEqual(lo, -6.02, places=1)
        self.assertAlmostEqual(hi, -6.02, places=1)
        lo, hi = band_db(b, 100.0)
        self.assertAlmostEqual(lo, 0.0, places=2)
        self.assertLess(hi, -70.0)
        self.assertEqual([round(f) for f in crossover_freqs(b, FS)], [1000])

    def test_sum_of_bands_is_flat(self):
        # LR4 low and high pass sum to an all-pass, also with the 3-way
        # phase alignment of the low band
        for fcs in ((1000.0,), (500.0, 4000.0)):
            b = decode_mbdrc(make_mbdrc_payload(fcs=fcs))
            freqs = [30.0, 300.0, 1000.0, 3000.0, 10000.0]
            bands = band_responses(b, freqs, FS)
            total = magnitude_db([sum(h[i] for h in bands) for i in range(len(freqs))])
            for v in total:
                self.assertAlmostEqual(v, 0.0, places=3)

    def test_four_way_crossover_freqs(self):
        b = decode_mbdrc(make_mbdrc_payload(fcs=(200.0, 1000.0, 5000.0)))
        self.assertEqual(b.num_bands, 4)
        fcs = crossover_freqs(b, FS)
        for got, want in zip(fcs, (200.0, 1000.0, 5000.0)):
            self.assertAlmostEqual(got / want, 1.0, places=3)
        # The pass bands are at about 0 dB at their centers
        for band, f in enumerate((50.0, 450.0, 2200.0, 15000.0)):
            self.assertGreater(band_db(b, f)[band], -1.0)
        # Coefficients are for 48 kHz, the frequencies scale with the rate
        self.assertAlmostEqual(crossover_freqs(b, 16000)[0] / (200.0 / 3), 1.0, places=3)

    def test_rejects_bad_payloads(self):
        p = make_mbdrc_payload()
        with self.assertRaises(EqBlobError):
            decode_mbdrc(p[:-1])
        bad = list(p)
        bad[1] = 1
        self.assertFalse(is_mbdrc_payload(bad))
        with self.assertRaises(EqBlobError):
            decode_mbdrc(bad)
        self.assertFalse(is_mbdrc_payload(p[:-1]))


class TestMbdrcNames(unittest.TestCase):
    def test_name_tags(self):
        self.assertEqual(name_tags("Post Mixer Speaker Playback MBDRC bytes"), frozenset({"MBDRC"}))
        self.assertEqual(name_tags("Post Mixer Speaker Playback DRC bytes"), frozenset({"DRC"}))
        self.assertEqual(blob_kind_from_name("/usr/share/alsa/ucm2/blobs/sof/ipc4/multiband_drc/x.bin"),
                         "mbdrc")
        self.assertEqual(blob_kind_from_name("MULTIBAND_DRC1.0 mbdrc_coef"), "mbdrc")
        self.assertEqual(blob_kind_from_name("Dmic0 Capture DRC bytes"), "drc")

    def test_decode_sof_blob_detects_mbdrc(self):
        data = wrap(make_mbdrc_payload())
        self.assertIsInstance(decode_sof_blob(data), MbdrcBlob)
        self.assertIsInstance(decode_sof_blob(data, "Post Mixer Speaker Playback MBDRC bytes"), MbdrcBlob)
        # sof-ctl CSV text: the same TLV, ABI header and payload words
        words = struct.unpack(f"<{len(data) // 4}I", data)
        csv = ",".join(str(w) for w in words).encode()
        self.assertIsInstance(decode_sof_blob(csv), MbdrcBlob)


class TestMbdrcPlot(unittest.TestCase):
    def _blob_plot(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            from sof_ucm import blob_plot
        except (ImportError, ValueError):
            self.skipTest("GTK4 not available")
        return blob_plot

    def test_crossover_spec(self):
        bp = self._blob_plot()
        b = decode_mbdrc(make_mbdrc_payload())
        spec = bp.mbdrc_crossover_spec(b, FS)
        labels = [c.label for c in spec.curves]
        self.assertEqual(labels[:3], ["band 0 (low)", "band 1 (mid)", "band 2 (high)"])
        self.assertIn("emphasis EQ (before the crossover, flat)", labels)
        self.assertTrue(spec.curves[-1].reference)
        self.assertEqual([m[1] for m in spec.markers], ["2000 Hz", "8000 Hz"])
        no_emp = bp.mbdrc_crossover_spec(decode_mbdrc(make_mbdrc_payload(emp=0)), FS)
        self.assertEqual(len(no_emp.curves), 4)
        # The band roll-off is cut to keep the pass bands and EQ readable
        self.assertEqual(spec.y_range, (-40.0, 10.0))

    def test_crossover_range_follows_emphasis(self):
        bp = self._blob_plot()
        # +12 dB emphasis and -12 dB de-emphasis above 6 kHz
        p = make_mbdrc_payload(emp_coef=biquad_words(*high_shelf(6000.0, 6.0)) * 2,
                               deemp_coef=biquad_words(*high_shelf(6000.0, -6.0)) * 2)
        spec = bp.mbdrc_crossover_spec(decode_mbdrc(p), FS)
        emp = next(c for c in spec.curves if c.channels == "emphasis")
        self.assertAlmostEqual(max(emp.db), 12.0, delta=0.1)
        self.assertNotIn("flat", emp.label)
        self.assertEqual(spec.y_range, (-40.0, 20.0))

    def test_drc_spec_groups_bands(self):
        bp = self._blob_plot()
        same = decode_mbdrc(make_mbdrc_payload())
        spec = bp.mbdrc_drc_spec(same)
        self.assertEqual([c.channels for c in spec.curves if not c.reference], ["bands 0,1,2"])
        self.assertEqual([m[1] for m in spec.markers], ["threshold"])
        diff = decode_mbdrc(make_mbdrc_payload(
            drc_args=[{"threshold": -40.0}, {}, {"enabled": 0}]))
        spec = bp.mbdrc_drc_spec(diff)
        self.assertEqual([c.channels for c in spec.curves if not c.reference],
                         ["band 0", "band 1", "band 2"])
        self.assertIn("DRC disabled", spec.curves[2].label)
        self.assertEqual([m[1] for m in spec.markers], ["thr 0", "thr 1"])
        # A disabled band passes through on the 1:1 line
        self.assertEqual(spec.curves[2].db, spec.curves[-1].db)
        text = bp.describe_mbdrc_blob(diff, FS)
        self.assertIn("crossover at 2000, 8000 Hz", text)
        self.assertIn("band 2 (high): DRC disabled", text)

    def test_window_shows_two_plots(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            from gi.repository import Gdk, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 not available")
        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("no display")
        from sof_ucm.blob_plot import BlobPlotWindow

        win = BlobPlotWindow(None, "MBDRC", decode_mbdrc(make_mbdrc_payload()), fs=FS)
        self.assertTrue(win.plot.get_visible() and win.plot2.get_visible())
        self.assertTrue(win.plot.spec.x_log)
        self.assertFalse(win.plot2.spec.x_log)
        self.assertIn("Multiband DRC: 3 bands", win.info_lbl.get_text())
        win.destroy()


if __name__ == "__main__":
    unittest.main()
