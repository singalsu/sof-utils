# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the MLS measurement signal processing and device detection."""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import octave_ref as ref  # noqa: E402
from sof_eq import devices, mls, prep, wavio  # noqa: E402

APLAY_L = """**** List of PLAYBACK Hardware Devices ****
card 0: sofhdadsp [sof-hda-dsp], device 0: HDA Analog (*) []
  Subdevices: 1/1
card 0: sofhdadsp [sof-hda-dsp], device 3: HDMI1 (*) [HDMI 1]
card 0: sofhdadsp [sof-hda-dsp], device 31: Deepbuffer HDA Analog (*) []
"""

ARECORD_L = """**** List of CAPTURE Hardware Devices ****
card 0: sofhdadsp [sof-hda-dsp], device 0: HDA Analog (*) []
card 0: sofhdadsp [sof-hda-dsp], device 6: DMIC Raw (*) []
card 1: C920 [HD Pro Webcam C920], device 0: USB Audio [USB Audio]
card 2: UMM6 [UMM-6], device 0: USB Audio [USB Audio]
"""


class TestMls(unittest.TestCase):
    def test_mls_bits_match_octave(self):
        bits, _ = mls.mlsp12(1, len(ref.MLS12_FIRST))
        self.assertEqual([int(b) for b in bits], ref.MLS12_FIRST)

    def test_selftest(self):
        z, mref = mls.test_signal()
        cap = mls.selftest_capture(z, nch=2)
        d = mls.find_test_signal(cap)
        self.assertIsNotNone(d)
        resp = mls.calc_response(mref, cap[d:d + mref.size, :])
        self.assertLess(mls.selftest_error_db(resp), -30)

    def test_markers_not_found_in_noise(self):
        rng = np.random.default_rng(1)
        with contextlib.redirect_stdout(io.StringIO()):
            d = mls.find_test_signal(1e-3 * rng.standard_normal(7 * mls.FS))
        self.assertIsNone(d)

    def test_wav_roundtrip(self):
        x = np.stack([np.linspace(-0.5, 0.5, 100), np.zeros(100)], axis=1)
        for bits in (16, 24, 32):
            y, fs = wavio.decode_wav(wavio.encode_wav(x, 48000, bits))
            self.assertEqual(fs, 48000)
            np.testing.assert_allclose(y, x, atol=2.0 ** (1 - bits))

    def test_calibration(self):
        resp = mls.MlsResponse(np.array([50.0, 100.0, 1000.0, 30000.0]), np.zeros((4, 1)))
        cal = mls.MicCalibration(np.array([20.0, 20000.0]), np.array([1.0, 3.0]))
        out = mls.apply_calibration(resp, cal)
        self.assertEqual(out.f.size, 3)
        self.assertLess(out.m_db[0, 0], -1.0)


class TestDevices(unittest.TestCase):
    def test_pick_speaker(self):
        spk = devices.pick_speaker(devices.parse_pcm_list(APLAY_L))
        self.assertEqual((spk.hw, spk.reason), ("hw:0,0", "sof-analog"))

    def test_pick_measurement_mic(self):
        mic = devices.pick_mic(devices.parse_pcm_list(ARECORD_L))
        self.assertEqual((mic.hw, mic.reason), ("hw:2,0", "measurement-usb"))
        self.assertEqual(devices.mic_tag(mic, mic.hw), "umm_6")

    def test_webcam_is_skipped(self):
        pcms = devices.parse_pcm_list(ARECORD_L.replace(
            "card 2: UMM6 [UMM-6], device 0: USB Audio [USB Audio]\n", ""))
        mic = devices.pick_mic(pcms)
        self.assertEqual((mic.hw, mic.reason), ("hw:0,6", "sof-dmic"))



class TestPrep(unittest.TestCase):
    def test_prep_speaker_and_mic_cards_once(self):
        with mock.patch.object(prep, "prep_passthrough") as pp:
            self.assertEqual(prep.prep_devices(None, ["hw:0,0", "hw:0,6"], log=lambda s: None),
                             [0])
            self.assertEqual(pp.call_count, 1)
            pp.reset_mock()
            self.assertEqual(prep.prep_devices(None, ["hw:0,0", "plughw:2,0", "default"],
                                               log=lambda s: None), [0, 2])
            self.assertEqual([c.args[1] for c in pp.call_args_list], [0, 2])


if __name__ == "__main__":
    unittest.main()
