# SPDX-License-Identifier: BSD-3-Clause
"""Unit tests for the SOF TDFB blob decoder, beam pattern and polar plot."""

import cmath
import math
import os
import struct
import sys
import unittest
from dataclasses import replace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from sof_ucm.eq_blob import SOF_ABI_MAGIC, EqBlobError, payload_words, words_from_data  # noqa: E402
from sof_ucm.model import KcontrolInfo  # noqa: E402
from sof_ucm.sof_blob import decode_sof_blob  # noqa: E402
from sof_ucm.tdfb_blob import (  # noqa: E402
    SPEED_OF_SOUND,
    STEER_R,
    TdfbBlob,
    beam_pattern_db,
    channel_groups,
    decode_tdfb,
    is_tdfb_payload,
    mic_spacing,
    with_mic_spacing,
)

MIC_Y = 102 / 4096   # +-24.9 mm (exact in Q4.12) line array along y like sof_bf_array_line.m


def fir(taps, shift=0):
    """sof_eq_fir_blob_quant() format: length, shift, 8 reserved, taps."""
    return [len(taps), shift] + [0] * 8 + list(taps)


def pack_tdfb(filters, num_filters, input_sel, out_mix, stream_mix, angles,
              mics, beam_off_mix=None, nout=2, mult=15, offs=-90):
    """Port of sof_bf_blob_pack.m, returns the payload words."""
    h = [0, 0, num_filters, nout, 1, len(mics), len(angles), 1 if beam_off_mix else 0,
         0, mult, offs, 0, 0, 0]
    for f in filters:
        h += f
    h += input_sel + out_mix + stream_mix
    if beam_off_mix:
        h += beam_off_mix
    for az, el, idx in angles:
        h += [az, el, idx, 0]
    for x, y, z in mics:
        h += [round(x * 4096), round(y * 4096), round(z * 4096), 0]
    if len(h) % 2:
        h.append(0)
    size = 2 * len(h)
    h[0], h[1] = size & 0xFFFF, size >> 16
    return [(h[i] & 0xFFFF) | ((h[i + 1] & 0xFFFF) << 16) for i in range(0, len(h), 2)]


def wrap(payload):
    hdr = [SOF_ABI_MAGIC, 0, 4 * len(payload), 0x0301A000, 0, 0, 0, 0]
    words = [3, 4 * (len(payload) + 8)] + hdr + payload
    return struct.pack(f"<{len(words)}I", *[w & 0xFFFFFFFF for w in words])


ONE = fir([16384, 0, 0, 0], shift=-1)   # 0.5 * 2 = 1.0 single tap
HALF = fir([16384, 0, 0, 0])            # 0.5


def two_beam_blob():
    """Two angle entries, ch0 and ch1 with different filters, beam off defined."""
    filters = [ONE, ONE, HALF, HALF,      # angle 0: ch0 = mic0 + mic1, ch1 = 0.5 (mic0 + mic1)
               ONE, HALF, HALF, ONE,      # angle 1
               ONE, ONE, ONE, ONE]        # beam off
    return pack_tdfb(filters, 4, [0, 1, 0, 1], [1, 1, 2, 2], [0, 0, 0, 0],
                     [(0, 0, 0), (30, 0, 4)], [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)],
                     beam_off_mix=[1, 0, 0, 2])


def two_beam_blob_offs(offs):
    """two_beam_blob() with another angle enum offset."""
    filters = [ONE, ONE, HALF, HALF, ONE, HALF, HALF, ONE, ONE, ONE, ONE, ONE]
    return pack_tdfb(filters, 4, [0, 1, 0, 1], [1, 1, 2, 2], [0, 0, 0, 0],
                     [(0, 0, 0), (30, 0, 4)], [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)],
                     beam_off_mix=[1, 0, 0, 2], offs=offs)


def ref_pair_db(w0, w1, f, az_deg):
    """Analytic response of two weighted mics at (0, +-MIC_Y, 0), source at STEER_R."""
    a = math.radians(az_deg)
    sx, sy = STEER_R * math.cos(a), STEER_R * math.sin(a)
    t0 = math.hypot(sx, sy - MIC_Y) / SPEED_OF_SOUND
    t1 = math.hypot(sx, sy + MIC_Y) / SPEED_OF_SOUND
    h = w0 * cmath.exp(-2j * math.pi * f * t0) + w1 * cmath.exp(-2j * math.pi * f * t1)
    return 20 * math.log10(abs(h))


class TestTdfbDecode(unittest.TestCase):
    def test_header_and_arrays(self):
        b = decode_tdfb(payload_words(words_from_data(wrap(two_beam_blob()))))
        self.assertIsInstance(b, TdfbBlob)
        self.assertEqual((b.num_filters, b.num_output_channels, b.num_angles), (4, 2, 2))
        self.assertTrue(b.beam_off_defined)
        self.assertEqual(len(b.filters), 12)
        self.assertAlmostEqual(b.filters[0][0], 1.0)
        self.assertAlmostEqual(b.filters[2][0], 0.5)
        self.assertEqual(b.input_channel_select, [0, 1, 0, 1])
        self.assertEqual(b.output_channel_mix, [1, 1, 2, 2])
        self.assertEqual(b.output_channel_mix_beam_off, [1, 0, 0, 2])
        self.assertEqual([(a.azimuth, a.filter_index) for a in b.angles], [(0, 0), (30, 4)])
        self.assertAlmostEqual(b.mics[0][1], MIC_Y, places=3)

    def test_channel_groups_and_enum(self):
        b = decode_tdfb(two_beam_blob())
        self.assertEqual(channel_groups(b, 0), [([0], [0, 1]), ([1], [2, 3])])
        # Beam off with 2 input and 2 output channels: frames copied as such
        self.assertEqual(channel_groups(b, None), [([0], [0]), ([1], [1])])
        self.assertEqual(b.angle_for_enum(6), 0)     # 6 * 15 - 90 = 0
        self.assertEqual(b.angle_for_enum(8), 1)     # 30
        self.assertEqual(b.angle_for_enum(15), 1)    # 135 -> nearest 30
        # The firmware wraps 540 to -180, not to +180
        from sof_ucm.tdfb_blob import _wrap_180
        self.assertEqual([_wrap_180(a) for a in (540, -540, 180, -180, 181, -181, 900)],
                         [-180, 180, 180, -180, -179, 179, -180])
        fixed = decode_tdfb(pack_tdfb([ONE, ONE] * 3, 2, [0, 1], [1, 2], [0, 0],
                                      [(0, 0, 0), (-180, 0, 2), (90, 0, 4)],
                                      [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)], mult=45))
        self.assertEqual(fixed.angle_for_enum(14), 1)     # 14 * 45 - 90 = 540 -> -180

    def test_beam_pattern_matches_analytic(self):
        b = decode_tdfb(two_beam_blob())
        az = [-90.0, -30.0, 0.0, 45.0, 90.0, 180.0]
        for f in (1000.0, 3000.0):
            got0 = beam_pattern_db(b, 0, 0, f, 48000, az, floor_db=-200)
            got1 = beam_pattern_db(b, 0, 1, f, 48000, az, floor_db=-200)
            got_a1 = beam_pattern_db(b, 1, 1, f, 48000, az, floor_db=-200)
            for i, a in enumerate(az):
                self.assertAlmostEqual(got0[i], ref_pair_db(1.0, 1.0, f, a), places=3)
                self.assertAlmostEqual(got1[i], ref_pair_db(0.5, 0.5, f, a), places=3)
                self.assertAlmostEqual(got_a1[i], ref_pair_db(0.5, 1.0, f, a), places=3)
        # Broadside sum of two unit mics is +6 dB
        self.assertAlmostEqual(beam_pattern_db(b, 0, 0, 1000.0, 48000, [0.0])[0], 6.02, places=2)
        # Beam off: one omni mic per channel
        off = beam_pattern_db(b, None, 1, 2000.0, 48000, [-60.0, 0.0, 120.0])
        for v in off:
            self.assertAlmostEqual(v, 0.0, places=6)

    def test_beam_off_is_pass_through(self):
        mics = [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)]
        # The firmware does not apply the beam-off filters (HALF here)
        filters = [ONE, ONE, HALF, HALF]
        b = decode_tdfb(pack_tdfb(filters, 2, [0, 1], [1, 1], [0, 0], [(0, 0, 0)], mics,
                                  beam_off_mix=[1, 2], nout=2))
        for ch in (0, 1):
            for v in beam_pattern_db(b, None, ch, 1000.0, 48000, [-90.0, 0.0, 45.0]):
                self.assertAlmostEqual(v, 0.0, places=6)
        self.assertEqual(channel_groups(b, None), [([0], [0]), ([1], [1])])
        # Equal input and output channel counts: the firmware copies input
        # channel N to output channel N whatever the mix is
        b = decode_tdfb(pack_tdfb([ONE, ONE], 2, [0, 1], [3, 3], [0, 0], [(0, 0, 0)], mics,
                                  nout=2))
        self.assertFalse(b.beam_off_defined)
        self.assertEqual(b.used_input_channels(), 2)
        self.assertEqual(channel_groups(b, None), [([0], [0]), ([1], [1])])
        # A 4 channel stream: the angle's mix routes the pass-through, the
        # last filter of the mix wins, both channels copy mic 1
        b4 = replace(b, input_channels=4)
        self.assertEqual(channel_groups(b4, None), [([0, 1], [1])])
        for v in beam_pattern_db(b4, None, 0, 1000.0, 48000, [-90.0, 0.0, 45.0]):
            self.assertAlmostEqual(v, 0.0, places=6)
        # Two mics into one output channel: mix routing, a mono pass-through
        b = decode_tdfb(pack_tdfb([ONE, ONE], 2, [0, 1], [1, 1], [0, 0], [(0, 0, 0)], mics,
                                  nout=1))
        self.assertEqual(channel_groups(b, None), [([0], [1])])

    def test_detection_and_errors(self):
        p = two_beam_blob()
        self.assertTrue(is_tdfb_payload(p))
        self.assertIsInstance(decode_sof_blob(wrap(p)), TdfbBlob)
        self.assertIsInstance(decode_sof_blob(wrap(p), "Dmic0 Capture TDFB bytes"), TdfbBlob)
        with self.assertRaises(EqBlobError):
            decode_tdfb(p[:-3])
        bad = list(p)
        bad[1] = (bad[1] & 0xFFFF) | (0 << 16)     # num_filters = 0
        self.assertFalse(is_tdfb_payload(bad))
        filters = [fir([16384], shift=-32768)] * 2
        overflow = pack_tdfb(filters, 2, [0, 1], [1, 1], [0, 0], [(0, 0, 0)],
                             [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)])
        with self.assertRaises(EqBlobError):
            decode_tdfb(overflow)
        # The firmware rejects angle_enum_mult 0, so does the decoder
        zero_mult = pack_tdfb([ONE, ONE], 2, [0, 1], [1, 2], [0, 0], [(0, 0, 0)],
                              [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)], mult=0)
        with self.assertRaises(EqBlobError):
            decode_tdfb(zero_mult)
        self.assertFalse(is_tdfb_payload(zero_mult))

    def test_mic_spacing_override(self):
        b = decode_tdfb(two_beam_blob())
        self.assertAlmostEqual(mic_spacing(b), 2 * MIC_Y, places=6)
        b2 = with_mic_spacing(b, 0.068)
        self.assertAlmostEqual(mic_spacing(b2), 0.068, places=9)
        self.assertAlmostEqual(b2.mics[0][1], 0.034, places=9)
        self.assertAlmostEqual(mic_spacing(b), 2 * MIC_Y, places=6)   # original untouched
        # Wider spacing narrows the beam: lower level at 60 degrees off axis
        narrow = beam_pattern_db(b2, 0, 0, 2000.0, 48000, [60.0])[0]
        wide = beam_pattern_db(b, 0, 0, 2000.0, 48000, [60.0])[0]
        self.assertLess(narrow, wide)
        # No mic locations: a line array is created for the used inputs
        nomic = TdfbBlob(**{**b.__dict__, "mics": [], "num_mic_locations": 0})
        b3 = with_mic_spacing(nomic, 0.05)
        self.assertEqual(len(b3.mics), 2)
        self.assertAlmostEqual(mic_spacing(b3), 0.05, places=9)

    def test_companion_controls(self):
        from sof_ucm.discovery import tdfb_companion_controls
        ks = [KcontrolInfo(numid=42, name="Dmic0 Capture TDFB bytes", ctl_type="BYTES"),
              KcontrolInfo(numid=43, name="Dmic0 Capture TDFB beam switch", ctl_type="BOOLEAN"),
              KcontrolInfo(numid=44, name="Dmic0 Capture TDFB angle set enum", ctl_type="ENUMERATED"),
              KcontrolInfo(numid=45, name="Dmic0 Capture DRC bytes", ctl_type="BYTES")]
        e, s = tdfb_companion_controls(ks, ks[0])
        self.assertEqual((e.numid, s.numid), (44, 43))
        # Another component whose name extends the base is not matched
        ks2 = [ks[0],
               KcontrolInfo(numid=50, name="Dmic0 Capture TDFB2 angle set enum",
                            ctl_type="ENUMERATED"),
               KcontrolInfo(numid=51, name="Dmic0 Capture TDFB2 beam switch", ctl_type="BOOLEAN")]
        self.assertEqual(tdfb_companion_controls(ks2, ks[0]), (None, None))
        self.assertEqual(tdfb_companion_controls(ks2 + ks[1:3], ks[0])[0].numid, 44)
        # Same names, another index: the controls of another instance
        other = [KcontrolInfo(numid=60, name="Dmic0 Capture TDFB beam switch",
                              ctl_type="BOOLEAN", index=1),
                 KcontrolInfo(numid=61, name="Dmic0 Capture TDFB angle set enum",
                              ctl_type="ENUMERATED", index=1)]
        e, s = tdfb_companion_controls(other + ks, ks[0])
        self.assertEqual((e.numid, s.numid), (44, 43))
        # Same names and index on another device
        dev = [KcontrolInfo(numid=63, name="Dmic0 Capture TDFB beam switch",
                            ctl_type="BOOLEAN", device=1)]
        self.assertEqual(tdfb_companion_controls(dev + ks, ks[0])[1].numid, 43)
        b1 = KcontrolInfo(numid=62, name="Dmic0 Capture TDFB bytes", ctl_type="BYTES", index=1)
        e, s = tdfb_companion_controls(ks + other + [b1], b1)
        self.assertEqual((e.numid, s.numid), (61, 60))

    def test_silent_outputs(self):
        try:
            from sof_ucm.blob_plot import tdfb_polar_spec, tdfb_views
        except (ImportError, ValueError):
            self.skipTest("cairo or GTK4 not available")
        from sof_ucm.tdfb_blob import silent_channels
        mics = [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)]
        # Output 1 of 2 gets no filter
        b = decode_tdfb(pack_tdfb([ONE, ONE], 2, [0, 1], [1, 1], [0, 0], [(0, 0, 0)], mics))
        self.assertEqual(silent_channels(b, 0), [1])
        views = tdfb_views(b, 0, 48000)
        self.assertEqual(views[-1], ("silent", "ch 1 silent (no filters)"))
        self.assertEqual(tdfb_polar_spec(b, 0, "silent", 48000).curves, [])
        # No output routed: the views still name the silent channels
        b = decode_tdfb(pack_tdfb([ONE, ONE], 2, [0, 1], [0, 0], [0, 0], [(0, 0, 0)], mics,
                                  nout=1))
        self.assertEqual(tdfb_views(b, 0, 48000), [("silent", "ch 0 silent (no filters)")])
        self.assertEqual(tdfb_views(b, None, 48000),
                         [("silent", "ch 0 silent (no microphone)")])


class TestTdfbPolarWindow(unittest.TestCase):
    def test_window_views_and_beam_selection(self):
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

        win = BlobPlotWindow(None, "TDFB", decode_tdfb(two_beam_blob()), fs=16000)
        self.assertTrue(win.polar.get_visible())
        self.assertFalse(win.plot.get_visible())
        self.assertEqual(win.angle_combo.get_active_id(), "a0")
        # Channels differ, so "all channels at f" views come first
        self.assertEqual(win.view_combo.get_active_id(), "f1000")
        self.assertEqual(len(win.polar.curves), 2)
        win.view_combo.set_active_id("g0")
        self.assertEqual([c.label.split(",")[0] for c in win.polar.curves],
                         ["1 kHz", "2 kHz", "3 kHz", "4 kHz"])
        # Mic spacing entry: blob design value by default, user value scales the
        # geometry, empty returns to the blob value, bad input is kept out
        self.assertEqual(win.spacing_entry.get_text(), "49.8")
        self.assertIsNone(win._mic_spacing_mm)
        win._on_spacing_changed()                             # unchanged text
        self.assertIsNone(win._mic_spacing_mm)
        win.view_combo.set_active_id("f2000")
        at_blob = win.polar.curves[0].db[240]                 # azimuth 60
        win.spacing_entry.set_text("100")
        win._on_spacing_changed()
        self.assertEqual(win._mic_spacing_mm, 100.0)
        self.assertIn("49.8", win.spacing_lbl.get_text())
        self.assertLess(win.polar.curves[0].db[240], at_blob)
        win.spacing_entry.set_text("abc")
        win._on_spacing_changed()
        self.assertEqual(win._mic_spacing_mm, 100.0)
        self.assertTrue(win.spacing_entry.has_css_class("error"))
        win.spacing_entry.set_text("")
        win._on_spacing_changed()
        self.assertIsNone(win._mic_spacing_mm)
        self.assertEqual(win.spacing_entry.get_text(), "49.8")
        self.assertAlmostEqual(win.polar.curves[0].db[240], at_blob, places=9)
        win._apply_tdfb_state((8, True))
        self.assertEqual(win.angle_combo.get_active_id(), "a1")
        self.assertEqual(win.polar.spec.steer_az, 30.0)
        win._apply_tdfb_state((8, False))
        self.assertEqual(win.angle_combo.get_active_id(), "off")
        self.assertIsNone(win.polar.spec.steer_az)
        # A failed switch read (None) is not a change, the beam stays off
        win._apply_tdfb_state((8, None))
        self.assertEqual(win.angle_combo.get_active_id(), "off")
        # A failed enum read does not change the beam either
        win._apply_tdfb_state((8, True))
        win.angle_combo.set_active_id("a0")                  # picked by hand
        win._apply_tdfb_state((None, True))
        self.assertEqual(win.angle_combo.get_active_id(), "a0")
        win._apply_tdfb_state((8, False))
        # Without an angle enum control, switch on restores the beam before off
        win._last_state = (None, False)
        win._apply_tdfb_state((None, True))
        self.assertEqual(win.angle_combo.get_active_id(), "a0")
        win.angle_combo.set_active_id("a1")
        win._apply_tdfb_state((None, False))
        self.assertEqual(win.angle_combo.get_active_id(), "off")
        win._apply_tdfb_state((None, True))
        self.assertEqual(win.angle_combo.get_active_id(), "a1")
        # A live blob with a new enum offset relabels the angles
        self.assertIn("(enum 8)", win.angle_combo.get_active_text())
        win.set_blob(decode_tdfb(two_beam_blob_offs(-60)))
        self.assertIn("(enum 6)", win.angle_combo.get_active_text())
        # Without a beam-off set in the blob the switch still selects beam off
        win.set_blob(decode_tdfb(pack_tdfb([ONE, ONE], 2, [0, 1], [1, 2], [0, 0],
                                           [(0, 0, 0)], [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)])))
        win._apply_tdfb_state((6, False))
        self.assertEqual(win.angle_combo.get_active_id(), "off")
        win.view_combo.set_active_id("f1000")
        self.assertEqual([c.label.split(",")[0] for c in win.polar.curves],
                         ["ch 0 (mic 0 pass-through)", "ch 1 (mic 1 pass-through)"])
        for cv in win.polar.curves:
            self.assertAlmostEqual(max(cv.db), 0.0, places=6)
            self.assertAlmostEqual(min(cv.db), 0.0, places=6)
        # The input channel count switches the beam off routing to the mix
        win.set_blob(decode_tdfb(pack_tdfb([ONE, ONE], 2, [0, 1], [3, 3], [0, 0],
                                           [(0, 0, 0)], [(0.0, MIC_Y, 0.0), (0.0, -MIC_Y, 0.0)])))
        self.assertEqual(win.inch_spin.get_value_as_int(), 2)
        win.view_combo.set_active_id("f1000")
        self.assertEqual([c.label.split(",")[0] for c in win.polar.curves],
                         ["ch 0 (mic 0 pass-through)", "ch 1 (mic 1 pass-through)"])
        win.inch_spin.set_value(4)
        self.assertEqual(win._input_channels, 4)
        # One group left: both channels copy mic 1
        self.assertTrue(win.view_combo.get_active_text().startswith("ch 0,1 at"))
        win.destroy()


if __name__ == "__main__":
    unittest.main()
