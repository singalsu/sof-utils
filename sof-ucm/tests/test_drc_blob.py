# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for the SOF DRC blob decoder and the common blob entry points."""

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
from sof_ucm.eq_blob import SOF_ABI_MAGIC, EqBlob, EqBlobError  # noqa: E402
from sof_ucm.model import KcontrolInfo  # noqa: E402
from sof_ucm.sof_blob import (  # noqa: E402
    blob_kind_from_name,
    cset_tlv_blob_ref,
    cset_tlv_name_hint,
    decode_sof_blob,
    is_plottable_bytes_kcontrol,
)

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

    def test_csv_and_dispatch_without_name(self):
        payload = make_drc_payload()
        csv = (",".join(str(w & 0xFFFFFFFF) for w in [3, 4 * (len(payload) + 8)]
                        + [SOF_ABI_MAGIC, 0, 4 * len(payload), 0x0301A000, 0, 0, 0, 0] + payload)).encode()
        self.assertIsInstance(decode_sof_blob(csv), DrcBlob)
        self.assertIsInstance(decode_sof_blob(wrap(payload), "Dmic0 Capture DRC bytes"), DrcBlob)

    def test_eq_blob_still_dispatches_to_eq(self):
        iir = [0, 2, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        iir[0] = 4 * len(iir)
        self.assertIsInstance(decode_sof_blob(wrap(iir), "EQIIR1.0 IIR bytes"), EqBlob)
        self.assertIsInstance(decode_sof_blob(wrap(iir)), EqBlob)

    def test_name_helpers(self):
        self.assertEqual(blob_kind_from_name("Dmic0 Capture DRC bytes"), "drc")
        self.assertEqual(blob_kind_from_name("DMIC0 Capture IIR Eq"), "iir")
        self.assertEqual(blob_kind_from_name("/blobs/eq_fir/pass.bin"), "fir")
        self.assertEqual(blob_kind_from_name("EQFIR bytes"), "fir")
        self.assertIsNone(blob_kind_from_name("Master Playback Volume"))
        self.assertTrue(is_plottable_bytes_kcontrol(
            KcontrolInfo(numid=1, name="Dmic0 Capture DRC bytes", ctl_type="BYTES")))
        self.assertTrue(is_plottable_bytes_kcontrol(
            KcontrolInfo(numid=2, name="DMIC0 Capture IIR Eq", ctl_type="BYTES")))
        self.assertTrue(is_plottable_bytes_kcontrol(
            KcontrolInfo(numid=3, name="Dmic0 Capture TDFB bytes", ctl_type="BYTES")))
        self.assertFalse(is_plottable_bytes_kcontrol(
            KcontrolInfo(numid=5, name="Dmic0 Capture TDFB angle set enum", ctl_type="ENUMERATED")))
        self.assertFalse(is_plottable_bytes_kcontrol(
            KcontrolInfo(numid=4, name="DRC switch", ctl_type="BOOLEAN")))
        self.assertEqual(
            cset_tlv_blob_ref("cset-tlv", "name='EQIIR1.0 IIR bytes' /blobs/eq_iir/flat.bin"),
            ("EQIIR1.0 IIR bytes", "/blobs/eq_iir/flat.bin"))
        self.assertEqual(
            cset_tlv_blob_ref("cset-tlv", "name='Post Mixer DRC bytes' /blobs/drc/speaker_default.bin"),
            ("Post Mixer DRC bytes", "/blobs/drc/speaker_default.bin"))
        self.assertIsNone(cset_tlv_blob_ref("cset-tlv", "name='${var:Iir}' ${var:EndpointIirBlob}"))
        self.assertIsNone(cset_tlv_blob_ref("cset", "name='EQ IIR' 1"))
        # A control name without a type tag, the path names the type
        self.assertEqual(
            cset_tlv_blob_ref("cset-tlv", "name='DSP coefficients' /blobs/eq_iir/flat.bin"),
            ("DSP coefficients", "/blobs/eq_iir/flat.bin"))
        self.assertIsNone(cset_tlv_blob_ref("cset-tlv", "name='DSP coefficients' /blobs/x.bin"))
        self.assertEqual(blob_kind_from_name(
            cset_tlv_name_hint("DSP coefficients", "/blobs/eq_iir/flat.bin")), "iir")
        self.assertEqual(cset_tlv_name_hint("Post Mixer DRC bytes", "/b/eq_iir/x.bin"),
                         "Post Mixer DRC bytes")

    def test_cset_tlv_element_selector_and_firmware_path(self):
        self.assertEqual(
            cset_tlv_blob_ref("cset-tlv", "iface=MIXER,name='EQIIR1.0 eqiir_coef_1' "
                                          "/blobs/eq_iir/flat.bin"),
            ("EQIIR1.0 eqiir_coef_1", "/blobs/eq_iir/flat.bin"))
        self.assertEqual(
            cset_tlv_blob_ref("cset-tlv", "\"name='Post Mixer DRC bytes'\" '/b/drc/x.bin'"),
            ("Post Mixer DRC bytes", "/b/drc/x.bin"))
        self.assertIsNone(cset_tlv_blob_ref("cset-tlv", "name='EQIIR1.0 IIR bytes"))
        self.assertEqual(blob_kind_from_name("/lib/firmware/intel/sof-ipc4/drc_speaker.bin"), "drc")
        self.assertIsNone(blob_kind_from_name("/lib/firmware/intel/sof-ipc4/speaker.bin"))


class TestDrcPlotWindow(unittest.TestCase):
    def test_drc_window_curve_and_markers(self):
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

        d = decode_drc_blob(wrap(make_drc_payload()))
        win = BlobPlotWindow(None, "DRC", d, fs=16000)
        spec = win.plot.spec
        self.assertFalse(spec.x_log)
        self.assertEqual([c.reference for c in spec.curves], [False, True])
        self.assertEqual([m[1] for m in spec.markers], ["threshold", "knee end"])
        self.assertEqual(spec.xs[-1], 0.0)
        self.assertIn("attack 9.0 ms", win.info_lbl.get_text())
        win.destroy()


if __name__ == "__main__":
    unittest.main()
