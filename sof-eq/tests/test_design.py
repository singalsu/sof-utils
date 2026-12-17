# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the EQ design against the SOF Octave tools."""

import os
import sys
import tempfile
import unittest

import numpy as np
from scipy import signal

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import octave_ref as ref  # noqa: E402
from sof_eq import blob, generate, parametric  # noqa: E402
from sof_eq.program_noise import BAND_DB, program_noise_with_info  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
MEAS = os.path.join(DATA, "mls_lenovo_21ajs29m0q.txt")


def blob_response_db(iir_blob: bytes, fir_blob: bytes, f):
    """Magnitude responses in dB of the first channel of IIR and FIR blobs."""
    h = np.ones(len(f), dtype=complex)
    for s in blob.decode_iir_blob(iir_blob).responses[0].sections:
        b, a = s.float_ba()
        _, hs = signal.freqz(b, a, worN=f, fs=48000)
        h *= hs * s.gain / 2**14 * 2.0 ** (-s.shift)
    taps = blob.decode_fir_blob(fir_blob).responses[0].float_taps()
    return parametric.db(h), parametric.db(parametric.fir_response(taps, f, 48000))


class TestParametric(unittest.TestCase):
    def test_responses_match_octave(self):
        rows = np.array(ref.PEQ_ROWS).reshape(-1, 4)
        for row, expect in zip(rows, ref.PEQ_DB):
            z, p, k = parametric.define_parametric_eq([row], 48000)
            got = parametric.db(parametric.zpk_response(z, p, k, ref.PEQ_F, 48000))
            np.testing.assert_allclose(got, expect, atol=1e-3, err_msg=str(row))


class TestProgramNoise(unittest.TestCase):
    def test_spectrum_and_crest(self):
        x, info = program_noise_with_info(48000, 10, 2.0, 1)
        self.assertAlmostEqual(float(np.max(np.abs(x))), 1.0)
        self.assertAlmostEqual(info.crest, 2.0, delta=0.03)
        np.testing.assert_allclose(info.band_db[2:-2], BAND_DB[2:-2], atol=0.3)


class TestGenerate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.res = generate.generate("LENOVO", "21AJS29M0Q", "speaker", MEAS,
                                    out_root=cls.tmp.name, verbose=False)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_fitted_poles_match_octave(self):
        p = np.asarray(self.res.eq.iir_extra_zpk[1])
        expect = np.array(ref.LENOVO_FIT_P_RE) + 1j * np.array(ref.LENOVO_FIT_P_IM)
        np.testing.assert_allclose(np.sort_complex(p), np.sort_complex(expect), atol=1e-6)

    def test_blob_response_matches_octave(self):
        # The shapes match the Octave design, the level differs by the
        # programme noise random phases used in the normalization
        f = np.logspace(np.log10(50), np.log10(20000), 300)
        oi = blob.read_blob_file(os.path.join(DATA, "octave_speaker_lenovo_21ajs29m0q_iir.txt"))
        of = blob.read_blob_file(os.path.join(DATA, "octave_speaker_lenovo_21ajs29m0q_fir.txt"))
        pi_db, pf_db = blob_response_db(self.res.iir_blob, self.res.fir_blob, f)
        oi_db, of_db = blob_response_db(oi, of, f)
        for got, expect in ((pi_db, oi_db), (pf_db, of_db)):
            d = got - expect
            self.assertLess(np.ptp(d), 0.05)
            self.assertLess(abs(np.mean(d)), 1.0)

    def test_files_written(self):
        for fn in self.res.files:
            self.assertTrue(os.path.isfile(fn), fn)
        with open(self.res.files[-1], encoding="utf-8") as fh:
            conf = fh.read()
        self.assertIn("Define.PostMixerAnalogPlaybackSpeakerIirBlob", conf)
        self.assertIn("Define.PostMixerSpeakerPlaybackFirBlob", conf)
        self.assertIn("speaker_lenovo_21ajs29m0q_iir.bin", conf)

    def test_no_clipping(self):
        self.assertGreater(self.res.clip.margin_db, -0.5)


class TestCorrectionLimit(unittest.TestCase):
    def test_no_correction_above_limit(self):
        meas = generate.load_measurement(MEAS, verbose=False)
        opt = generate.LevySmOptions(f_flat=5000)
        eq = generate.design_blobs(meas, opt, None, verbose=False).eq
        k = (eq.f > 6000) & (eq.f < 16000)
        self.assertLess(np.ptp(eq.tot_eq_db[k]), 1.0)
        self.assertEqual(eq.fmax_fir, 5000)
        self.assertIsNotNone(eq.fit_target_db)


class TestNames(unittest.TestCase):
    def test_validation(self):
        from sof_eq import ucm_conf
        self.assertEqual(ucm_conf.blob_base_name("Acme Ltd.", "Model 100", "Speaker"),
                         "speaker_acme_ltd_model_100")
        for bad in ("a/b", "..", "x\n"):
            with self.assertRaises(ValueError):
                ucm_conf.validate_dmi_field("sys_vendor", bad)
        with self.assertRaises(ValueError):
            ucm_conf.validate_endpoint("spk1")


if __name__ == "__main__":
    unittest.main()
