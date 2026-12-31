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
MEAS = os.path.join(DATA, "mls_synthetic_speaker.txt")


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
        # The crest factor 2, the 12 dB maximum boost, the 1/3 octave fit
        # target smoothing, no fit weight above 12 kHz, the 7 kHz FIR band end
        # and the FIR Kaiser window beta 10 of the SOF Octave tool, for the
        # comparison with its reference design
        cls.res = generate.generate("ACME", "LAPTOP-1", "speaker", MEAS,
                                    out_root=cls.tmp.name, verbose=False, crest=2.0,
                                    opt=generate.LevySmOptions(max_boost=12.0, noct=1 / 3,
                                                               hold_hi=False),
                                    fir_opt=generate.FirOptions(fmax=7000.0, beta=10.0))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_fitted_poles_match_octave(self):
        p = np.asarray(self.res.eq.iir_extra_zpk[1])
        expect = np.array(ref.SYNTH_FIT_P_RE) + 1j * np.array(ref.SYNTH_FIT_P_IM)
        np.testing.assert_allclose(np.sort_complex(p), np.sort_complex(expect), atol=1e-6)

    def test_blob_response_matches_octave(self):
        # The shapes match the Octave design, the level differs by the
        # programme noise random phases used in the normalization
        f = np.logspace(np.log10(50), np.log10(20000), 300)
        oi = blob.read_blob_file(os.path.join(DATA, "octave_speaker_acme_laptop_1_iir.txt"))
        of = blob.read_blob_file(os.path.join(DATA, "octave_speaker_acme_laptop_1_fir.txt"))
        pi_db, pf_db = blob_response_db(self.res.iir_blob, self.res.fir_blob, f)
        oi_db, of_db = blob_response_db(oi, of, f)
        for got, expect in ((pi_db, oi_db), (pf_db, of_db)):
            d = got - expect
            self.assertLess(np.ptp(d), 0.05)
            self.assertLess(abs(np.mean(d)), 1.0)

    def test_ucm_tarball_extracts_into_the_blob_root(self):
        import tarfile
        from sof_eq import ucm_conf
        installed = ("# sof-eq headphone EQ begin\n"
                     'Define.PostMixerAnalogPlaybackHeadphoneIirBlob "hp.bin"\n'
                     "# sof-eq headphone EQ end\n")
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as root:
            tar_path, files = generate.write_ucm_tarball(
                self.res, "ACME", "LAPTOP-1", "speaker", out, blob_root=root,
                installed_conf=installed)
            self.assertEqual(os.path.basename(tar_path), "speaker_acme_laptop_1_ucm2.tar.gz")
            self.assertEqual(sorted(os.listdir(out)),
                             ["sof-ctl", "speaker_acme_laptop_1_ucm2.tar.gz"])
            self.assertTrue(all(f.startswith(os.path.join(out, "sof-ctl")) for f in files))
            with tarfile.open(tar_path) as tar:
                if hasattr(tarfile, "data_filter"):
                    tar.extractall(root, filter="data")
                else:
                    # Python before the extraction filter backport, the
                    # archive is the one generated above
                    tar.extractall(root)
            conf = os.path.join(root, "product_configs", "ACME", "LAPTOP-1.conf")
            with open(conf, encoding="utf-8") as fh:
                text = fh.read()
            # The blob paths of the config resolve in the extracted tree
            for ext in ("iir", "fir"):
                path = os.path.join(root, "ipc4", f"eq_{ext}", f"speaker_acme_laptop_1_{ext}.bin")
                self.assertTrue(os.path.isfile(path))
                self.assertIn(f'"{path}"', text)
            self.assertIn("HeadphoneIirBlob", text)
        # A vendor that would escape the temporary tree writes nothing
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as victim:
            with self.assertRaises(ValueError):
                generate.write_ucm_tarball(self.res, victim, "LAPTOP-1", "speaker", out,
                                           installed_conf="x\n")
            self.assertEqual(os.listdir(victim), [])
            self.assertEqual(os.listdir(out), [])
        hint = "\n".join(ucm_conf.tarball_install_hint("/x/a b.tar.gz", "/ucm/blobs/sof"))
        self.assertIn("sudo tar -xzf '/x/a b.tar.gz' -C /ucm/blobs/sof", hint)

    def test_crest_factor_sets_the_level(self):
        # A high-pass only EQ: the clipped programme signal peaks rise
        # through the high-pass, the less, the higher the crest factor
        meas = generate.load_measurement(MEAS, verbose=False)
        opt = generate.LevySmOptions(n_bq=0)
        fir = generate.FirOptions(length=0)
        g = {c: generate.design_blobs(meas, opt, fir, verbose=False, headroom_db=0,
                                      crest=c).gain_1k_db for c in (2.0, 3.0, 4.0)}
        self.assertAlmostEqual(g[2.0], -5.3, delta=0.5)
        self.assertAlmostEqual(g[3.0], -2.9, delta=0.5)
        self.assertAlmostEqual(g[4.0], -0.9, delta=0.5)
        res = generate.design_blobs(meas, opt, fir, verbose=False, crest=3.0)
        self.assertEqual(res.eq.norm_program_noise_crest, 3.0)
        self.assertIn("crest factor 3", res.clip.report())
        with self.assertRaises(ValueError):
            generate.design_eq(meas, opt, verbose=False, crest=1.0)

    def test_files_written(self):
        for fn in self.res.files:
            self.assertTrue(os.path.isfile(fn), fn)
        with open(self.res.files[4], encoding="utf-8") as fh:
            conf = fh.read()
        self.assertIn("Define.PostMixerAnalogPlaybackSpeakerIirBlob", conf)
        self.assertIn("Define.PostMixerSpeakerPlaybackFirBlob", conf)
        self.assertIn("speaker_acme_laptop_1_iir.bin", conf)

    def test_no_clipping(self):
        self.assertGreater(self.res.clip.margin_db, -0.5)

    def test_design_settings_in_product_conf(self):
        # The settings to repeat the design are in the comments
        from sof_eq import ucm_conf
        conf = ucm_conf.product_conf_text("ACME", "LAPTOP-1", "speaker", "spk",
                                          self.res.eq)
        for line in ("#         mls_synthetic_speaker.txt",
                     "#     fitted biquads = 3",
                     "#     max boost      = 12 dB",
                     "#     target         = high-pass 80 Hz, low-pass 10000 Hz",
                     "#     headroom       = 1 dB",
                     "#     crest factor   = 2"):
            self.assertIn(line + "\n", conf)
        self.assertNotIn("#     correction ", conf)
        eq = self.res.eq.copy()
        eq.fit_opt = generate.LevySmOptions(f_correct_hi=5000)
        conf = ucm_conf.product_conf_text("ACME", "LAPTOP-1", "speaker", "spk", eq)
        self.assertIn("#     correction     = [-, 5000] Hz\n", conf)

    def test_blob_root_is_quoted(self):
        from sof_eq import ucm_conf
        conf = ucm_conf.product_conf_text("ACME", "LAPTOP-1", "speaker", "spk",
                                          self.res.eq, blob_root='/tmp/a"b\\c')
        self.assertIn('Define.PostMixerSpeakerPlaybackIirBlob '
                      '"/tmp/a\\"b\\\\c/ipc4/eq_iir/spk_iir.bin"', conf)


class TestLevySm(unittest.TestCase):
    def test_no_fitted_biquads(self):
        from sof_eq.levy_sm import LevySmOptions, levy_sm_fit
        f = np.logspace(np.log10(20), np.log10(20000), 500)
        z, p, _k, _info = levy_sm_fit(f, np.zeros(f.size), 48000, LevySmOptions(n_bq=0))
        self.assertEqual((len(z), len(p)), (0, 0))
        with tempfile.TemporaryDirectory() as d:
            res = generate.generate("ACME", "LAPTOP-1", "speaker", MEAS, out_root=d,
                                    opt=LevySmOptions(n_bq=0), verbose=False)
        self.assertEqual(len(res.eq.peq), 1)          # the high-pass only
        with self.assertRaises(ValueError):
            levy_sm_fit(f, np.zeros(f.size), 48000, LevySmOptions(n_bq=-1))

    def test_fit_band_above_the_soft_edge(self):
        # A fit band to 20 kHz follows the target above f_hi = 12 kHz
        from sof_eq.levy_sm import LevySmOptions, levy_sm_fit
        f = np.logspace(np.log10(20), np.log10(20000), 500)
        d = np.interp(f, [20, 12000, 18000, 20000], [0, 0, -15, -15])
        z, p, k, _info = levy_sm_fit(f, d, 48000, LevySmOptions(fmax=20000))
        _w, h = signal.freqz_zpk(z, p, k, worN=[1000, 16000], fs=48000)
        self.assertLess(20 * np.log10(abs(h[1]) / abs(h[0])), -6)


    def test_narrow_detail_is_not_fitted_with_a_high_q(self):
        # A narrow dip of the correction, 0.1 octave standard deviation, is
        # fitted with a zero Q of about 6 with the 1/3 octave smoothing of
        # the Octave tool, under 4.5 with the 1/2 octave smoothing
        from sof_eq.levy_sm import LevySmOptions, levy_sm_fit
        f = np.logspace(np.log10(20), np.log10(20000), 1000)
        d = (np.interp(np.log(f), np.log([20, 300, 3000, 20000]), [0, 6, 0, 0])
             - 5 * np.exp(-0.5 * (np.log2(f / 4500) / 0.1) ** 2))
        z, p, _k, _info = levy_sm_fit(f, d, 48000, LevySmOptions(highpass=100))
        for r in (z, p):
            s = np.log(r[r.imag > 0]) * 48000
            self.assertLess(np.max(np.abs(s) / (-2 * s.real)), 4.5)

    def test_target_lowpass_adapts_to_the_treble(self):
        # The target low-pass is kept for a speaker that follows it and
        # lowered for one that falls fast, so the correction from 5 kHz to
        # 12 kHz asks for at most the max boost, not under 3 kHz
        from sof_eq.levy_sm import LevySmOptions, adapt_lowpass, smooth_noct
        from sof_eq.parametric import PEQ_LP2

        def lp_db(fc):
            z, p, k = parametric.define_parametric_eq([[PEQ_LP2, fc, 0, 0]], 48000)
            return parametric.db(parametric.zpk_response(z, p, k, f, 48000))

        f = np.logspace(np.log10(20), np.log10(24000), 2000)
        opt = LevySmOptions(highpass=100)
        lowpass = {}
        for fall in (4.0, 30.0, 80.0):
            meas = -np.interp(np.log(f), np.log([20, 4000, 12000, 24000]),
                              [0, 0, fall, fall + 6])
            lowpass[fall] = adapt_lowpass(f, lp_db(opt.lowpass) - meas, 48000, opt)
            if fall == 30.0:
                d = lp_db(lowpass[fall]) - meas
                valid = np.isfinite(d) & (f < 24000)
                d_s = smooth_noct(f, d, opt.noct, valid)
                ref = np.median(d_s[(f >= 500) & (f <= 5000)])
                self.assertLessEqual(np.max(d_s[(f >= 5000) & (f <= 12000)]) - ref,
                                     opt.max_boost)
        self.assertEqual(lowpass[4.0], opt.lowpass)
        self.assertTrue(3000 < lowpass[30.0] < 6000)
        self.assertEqual(lowpass[80.0], 3000)

    def test_fir_band_ends_at_the_iir_soft_edge(self):
        # The FIR corrects up to where the IIR fit holds the EQ gain
        from sof_eq.levy_sm import LevySmOptions
        self.assertEqual(generate.FirOptions().fmax, LevySmOptions().f_hi)
        eq = generate.design_eq(generate.load_measurement(MEAS, verbose=False), verbose=False)
        self.assertEqual(eq.fmax_fir, 12000)

    def test_built_in_microphone_is_detected(self):
        # A treble rise as with a microphone in the laptop lid limits the
        # correction to 2 kHz, the synthetic speaker is not limited
        meas = generate.load_measurement(MEAS, verbose=False)
        self.assertLess(generate.treble_over_1k_db(meas), generate.BUILT_IN_MIC_TREBLE_DB)
        self.assertIsNone(generate.auto_correct_up_to(meas))
        self.assertEqual(generate.describe_built_in_mic(meas), "")
        rise = np.interp(np.log(meas.f), np.log([1, 2000, 10000, 1e5]), [0, 0, 20, 20])
        lid = generate.Measurement(meas.f, meas.m_db + rise)
        self.assertGreater(generate.treble_over_1k_db(lid), generate.BUILT_IN_MIC_TREBLE_DB)
        self.assertEqual(generate.auto_correct_up_to(lid), 2000)
        self.assertIn("laptop lid", generate.describe_built_in_mic(lid))
        # Not decided without the treble band
        low = generate.Measurement(meas.f[meas.f < 8000], meas.m_db[meas.f < 8000])
        self.assertIsNone(generate.treble_over_1k_db(low))
        self.assertIsNone(generate.auto_correct_up_to(low))

    def test_fit_bands_end_at_the_correction_limit(self):
        # Above the correction range the target is held, the full weight IIR
        # fit band and the FIR band end there
        meas = generate.load_measurement(MEAS, verbose=False)
        eq = generate.design_eq(meas, generate.LevySmOptions(f_correct_hi=3000), False)
        self.assertEqual((eq.fit_opt.fmax, eq.fmax_fir), (3000, 3000))
        eq = generate.design_eq(meas, generate.LevySmOptions(f_correct_hi=10000), False)
        self.assertEqual((eq.fit_opt.fmax, eq.fmax_fir), (8000, 10000))

    def test_auto_lowpass_of_a_measurement(self):
        # The default low-pass for the synthetic speaker, a lower one when its
        # treble falls 24 dB more from 5 kHz to 12 kHz
        meas = generate.load_measurement(MEAS, verbose=False)
        self.assertEqual(generate.auto_lowpass(meas), generate.DEFAULT_LOWPASS_HZ)
        fall = np.interp(np.log(meas.f), np.log([1, 5000, 12000, 1e5]), [0, 0, -24, -24])
        dull = generate.Measurement(meas.f, meas.m_db + fall)
        lowpass = generate.auto_lowpass(dull)
        self.assertLess(lowpass, 8000)
        self.assertGreater(generate.auto_lowpass(dull, max_boost=12), lowpass)
        self.assertIn("lowered from 10000 Hz", generate.describe_lowpass(lowpass, 8))

    def test_gain_is_held_above_the_fit_band(self):
        # The IIR keeps about its 12 kHz gain up to fs / 2, without the
        # weight above 12 kHz it boosts a treble shelf
        from sof_eq.levy_sm import LevySmOptions
        meas = generate.load_measurement(MEAS, verbose=False)
        rise = {}
        for hold in (True, False):
            eq = generate.design_eq(meas, LevySmOptions(lowpass=4000, hold_hi=hold), False)
            g = np.interp([12000, 16000, 20000, 23500], eq.f, eq.iir_eq_db)
            rise[hold] = np.max(np.abs(g[1:] - g[0]))
        self.assertLess(rise[True], 3)
        self.assertGreater(rise[False], 4)


class TestMeasurementFile(unittest.TestCase):
    def test_bad_frequency_grid_is_rejected(self):
        for rows in ("100, 1\n50, 2\n200, 3\n", "100, 1\nnan, 2\n200, 3\n",
                     "0, 1\n100, 2\n"):
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
                fh.write(rows)
            try:
                with self.assertRaises(ValueError):
                    generate.load_measurement(fh.name, verbose=False)
            finally:
                os.unlink(fh.name)


class TestFirBand(unittest.TestCase):
    def test_fir_band_up_to_20khz(self):
        # The FIR band edge stays under the -inf dB of the target low-pass
        # at fs / 2, the edges the user interface allows are designed
        meas = generate.load_measurement(MEAS, verbose=False)
        for fmax in (19000.0, 20000.0):
            res = generate.design_blobs(meas, None, generate.FirOptions(fmax=fmax),
                                        verbose=False)
            self.assertTrue(np.all(np.isfinite(res.eq.t_fir_db)))
            self.assertTrue(np.all(np.isfinite(res.eq.b_fir)))
            self.assertLess(res.eq.fmax_fir, fmax)


class TestCorrectionLimit(unittest.TestCase):
    def test_correction_range_outside_the_fir_band(self):
        # The IIR corrects, the FIR is a pass-through
        from sof_eq import ucm_conf
        meas = generate.load_measurement(MEAS, verbose=False)
        for opt in (generate.LevySmOptions(f_correct_lo=13000),
                    generate.LevySmOptions(f_correct_hi=300)):
            res = generate.design_blobs(meas, opt, None, verbose=False)
            self.assertFalse(res.eq.enable_fir)
            np.testing.assert_array_equal(res.eq.b_fir, [1.0])
            conf = ucm_conf.product_conf_text("ACME", "L", "speaker", "x", res.eq)
            self.assertIn("FIR: pass-through", conf)

    @classmethod
    def setUpClass(cls):
        cls.meas = generate.load_measurement(MEAS, verbose=False)

    def test_no_correction_above_limit(self):
        opt = generate.LevySmOptions(f_correct_hi=5000)
        eq = generate.design_blobs(self.meas, opt, None, verbose=False).eq
        k = (eq.f > 6000) & (eq.f < 16000)
        self.assertLess(np.ptp(eq.tot_eq_db[k]), 1.0)
        self.assertEqual(eq.fmax_fir, 5000)
        self.assertIsNotNone(eq.fit_target_db)

    def test_no_correction_below_limit(self):
        # The fit band edge alone does not stop the bass boost, the fit
        # follows the target with a lower weight down to 100 Hz
        opt = generate.LevySmOptions(f_correct_lo=1000)
        eq = generate.design_blobs(self.meas, opt, generate.FirOptions(), verbose=False).eq
        k = (eq.f > 150) & (eq.f < 800)
        self.assertLess(np.ptp(eq.tot_eq_db[k]), 1.5)
        self.assertEqual(eq.fmin_fir, 1000)
        # The fixed high-pass still cuts below the correction range
        k40 = np.argmin(np.abs(eq.f - 40))
        k1k = np.argmin(np.abs(eq.f - 1000))
        self.assertLess(eq.tot_eq_db[k40] - eq.tot_eq_db[k1k], -6.0)
        default = generate.design_eq(self.meas, generate.LevySmOptions(), verbose=False)
        self.assertGreater(np.ptp(default.tot_eq_db[k]), 5.0)

    def test_empty_range(self):
        opt = generate.LevySmOptions(f_correct_lo=3000, f_correct_hi=2000)
        with self.assertRaises(ValueError):
            generate.design_eq(self.meas, opt, verbose=False)

    def test_highpass(self):
        opt = generate.LevySmOptions(highpass=150)
        eq = generate.design_eq(self.meas, opt, verbose=False)
        self.assertEqual(eq.peq, [[parametric.PEQ_HP2, 150, 0, 0]])
        self.assertEqual(eq.parametric_target_response[0], [parametric.PEQ_HP2, 150, 0, 0])
        k100 = np.argmin(np.abs(eq.f - 100))
        k1k = np.argmin(np.abs(eq.f - 1000))
        hp = eq.tot_eq_db[k100] - eq.tot_eq_db[k1k]
        default = generate.design_eq(self.meas, generate.LevySmOptions(), verbose=False)
        self.assertLess(hp, default.tot_eq_db[k100] - default.tot_eq_db[k1k] - 3.0)


class TestHeadroom(unittest.TestCase):
    def test_headroom_sets_output_level(self):
        meas = generate.load_measurement(MEAS, verbose=False)
        levels = []
        for h in (0.0, 3.0):
            eq = generate.design_eq(meas, generate.LevySmOptions(), verbose=False, headroom_db=h)
            self.assertEqual(eq.norm_program_noise_margin_db, h)
            levels.append(eq.tot_eq_db[np.argmin(np.abs(eq.f - 1000))])
        self.assertAlmostEqual(levels[0] - levels[1], 3.0, delta=0.01)


class TestProductConf(unittest.TestCase):
    def _section(self, ep, name):
        e = ep.capitalize()
        return (f"# {ep} EQ\n"
                f'Define.PostMixerAnalogPlayback{e}IirBlob "/b/{name}_iir.bin"\n'
                f'Define.PostMixer{e}PlaybackIirBlob "/b/{name}_iir.bin"\n')

    def test_other_endpoints_are_kept(self):
        from sof_eq import ucm_conf
        with tempfile.TemporaryDirectory() as d:
            fn = os.path.join(d, "ACME", "LAPTOP-1.conf")
            ucm_conf.write_product_conf(fn, self._section("speaker", "spk1"), "speaker")
            ucm_conf.write_product_conf(fn, self._section("headphone", "hp1"), "headphone")
            ucm_conf.write_product_conf(fn, self._section("speaker", "spk2"), "speaker")
            with open(fn, encoding="utf-8") as fh:
                text = fh.read()
        self.assertIn("hp1_iir.bin", text)
        self.assertIn("spk2_iir.bin", text)
        self.assertNotIn("spk1", text)
        self.assertEqual(text.count("Define.PostMixerAnalogPlaybackSpeakerIirBlob"), 1)

    def test_unmarked_file(self):
        from sof_eq import ucm_conf
        old = "# Octave generated\n" + self._section("speaker", "old").replace("# speaker EQ\n", "")
        new = ucm_conf.merge_product_conf(old, "speaker", self._section("speaker", "new"))
        self.assertNotIn("Octave generated", new)
        self.assertNotIn("old_iir", new)
        old = "# Manual\nDefine.Other \"x\"\n" + self._section("speaker", "old")
        new = ucm_conf.merge_product_conf(old, "speaker", self._section("speaker", "new"))
        self.assertIn('Define.Other "x"', new)
        self.assertNotIn("old_iir", new)
        self.assertIn("new_iir", new)
        # Other statements than Define lines are kept too
        for extra in ('Include.x.File "/x.conf"', 'Define {\n\tOther "x"\n}'):
            old = "# Manual\n" + extra + "\n" + self._section("speaker", "old")
            new = ucm_conf.merge_product_conf(old, "speaker", self._section("speaker", "new"))
            self.assertIn(extra, new)
            self.assertNotIn("old_iir", new)
            self.assertIn("new_iir", new)


class TestInstallHint(unittest.TestCase):
    def test_conf_is_not_overwritten(self):
        from sof_eq import ucm_conf
        lines = ucm_conf.install_hint("out", "/ucm/blobs/sof", "Dell Inc.", "Precision 5490",
                                      "speaker")
        text = "\n".join(lines)
        self.assertIn("sudo cp -r out/ipc4 /ucm/blobs/sof/", text)
        self.assertIn("sudo cp -n 'out/product_configs/Dell Inc./Precision 5490.conf' "
                      "'/ucm/blobs/sof/product_configs/Dell Inc./Precision 5490.conf'", text)
        self.assertNotIn("cp -r out/product_configs", text)
        self.assertIn("sudo cp 'out/product_configs/Dell Inc./Precision 5490-speaker-eq.txt' "
                      "'/ucm/blobs/sof/product_configs/Dell Inc./Precision 5490-speaker-eq.txt'",
                      text)
        self.assertIn("# sof-eq speaker EQ begin", text)
        # The DRC section copies the DRC design data, not the EQ one
        drc = "\n".join(ucm_conf.install_hint("out", "/ucm/blobs/sof", "Dell Inc.",
                                               "Precision 5490", "speaker", section="DRC"))
        self.assertIn("sudo cp 'out/product_configs/Dell Inc./Precision 5490-speaker-drc.csv' ",
                      drc)
        self.assertNotIn("-eq.txt", drc)
        # The directories first, cp -r into a missing blob root drops ipc4/
        self.assertLess(text.index("sudo mkdir -p"), text.index("sudo cp -r"))


class TestDesignData(unittest.TestCase):
    def test_design_is_reproduced(self):
        from sof_eq.levy_sm import LevySmOptions
        opt = LevySmOptions(n_bq=3, highpass=95.0, lowpass=6674.199, max_boost=6.5,
                            f_correct_hi=2000.0)
        fir = generate.FirOptions(length=47, beta=5.5)
        with tempfile.TemporaryDirectory() as d:
            res = generate.generate("Dell Inc.", "Precision 5490", "speaker", [MEAS, MEAS],
                                    out_root=d, opt=opt, verbose=False, fir_opt=fir,
                                    headroom_db=2.0, crest=4.0)
            fn = os.path.join(d, "product_configs", "Dell Inc.",
                              "Precision 5490-speaker-eq.txt")
            self.assertEqual(res.files[5], fn)
            with open(fn, encoding="utf-8") as fh:
                text = fh.read()
            meas = generate.load_measurement(fn, verbose=False)
            again = generate.design_blobs(meas, opt, fir, verbose=False, headroom_db=2.0,
                                          crest=4.0)
        self.assertEqual(again.iir_blob, res.iir_blob)
        self.assertEqual(again.fir_blob, res.fir_blob)
        self.assertTrue(text.startswith("# sof-eq speaker EQ design data, sof-eq "))
        # The DMI names as in the measurement files
        self.assertIn("\n# sys_vendor: Dell Inc.\n# product_name: Precision 5490\n", text)
        settings = {}
        for line in text.splitlines():
            if line.startswith("# sof-eq ") and ":" in line:
                name, _, rest = line[len("# sof-eq "):].partition(": ")
                settings[name] = rest.split()[0]
        # The settings as given, the fit and FIR band ends before the
        # correction range limits them
        self.assertEqual(settings, {
            "endpoint": "speaker", "fitted_biquads": "3", "highpass_hz": "95",
            "lowpass_hz": "6674.199", "fit_from_hz": "150", "fit_to_hz": "8000",
            "max_boost_db": "6.5", "correct_from_hz": "none", "correct_up_to_hz": "2000",
            "headroom_db": "2", "crest_factor": "4", "fir_length": "47",
            "fir_from_hz": "400", "fir_to_hz": "12000", "fir_kaiser_beta": "5.5"})
        self.assertEqual(text.count("#     mls_synthetic_speaker.txt"), 2)

    def test_settings_are_read(self):
        from sof_eq import design_data
        from sof_eq.levy_sm import LevySmOptions
        opt = LevySmOptions(n_bq=2, lowpass=6674.199, f_correct_lo=200.0)
        with tempfile.TemporaryDirectory() as d:
            res = generate.generate("ACME", "LAPTOP-1", "speaker", MEAS, out_root=d, opt=opt,
                                    verbose=False)
            fn = res.files[5]
            got = design_data.read_design_settings(fn)
            self.assertEqual(got, dict(design_data.design_settings(res.eq, "speaker")))
            self.assertEqual((got["fitted_biquads"], got["lowpass_hz"], got["correct_from_hz"],
                              got["correct_up_to_hz"]), (2, 6674.199, 200.0, None))
            self.assertIsInstance(got["fitted_biquads"], int)
            # A measurement file has none, the settings of several files
            # are not used
            self.assertEqual(design_data.read_design_settings(MEAS), {})
            self.assertEqual(design_data.measurement_settings([fn]), (got, fn))
            self.assertEqual(design_data.measurement_settings([MEAS]), ({}, ""))
            self.assertEqual(design_data.measurement_settings([MEAS, fn]), ({}, fn))
            with open(fn, encoding="utf-8") as fh:
                text = fh.read()
            for old, new in (("max_boost_db: 8 ", "max_boost_db: none "),
                             ("fitted_biquads: 2 ", "fitted_biquads: 2.5 "),
                             ("max_boost_db: 8 ", "max_boost_db: nan ")):
                self.assertIn(old, text)
                bad = os.path.join(d, "bad.txt")
                with open(bad, "w", encoding="utf-8") as fh:
                    fh.write(text.replace(old, new))
                with self.assertRaises(ValueError):
                    design_data.read_design_settings(bad)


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


class TestFitFrom(unittest.TestCase):
    """The automatic IIR fit start from the bass -3 dB point."""

    @staticmethod
    def _response(f, corner, dip_hz=None):
        # 2nd order high-pass at ``corner`` (-3 dB there), optionally a
        # 6 dB dip between it and 1 kHz
        f = np.asarray(f, dtype=float)
        x = (f / corner) ** 2
        m = 10 * np.log10(x ** 2 / (1 + x ** 2))
        if dip_hz:
            m = m - 6.0 * np.exp(-(np.log2(f / dip_hz) / 0.1) ** 2)
        return m

    def test_bass_corner(self):
        f = np.geomspace(20, 20000, 2000)
        m = self._response(f, 300.0)
        m_ref = np.interp(1000.0, f, m)
        c = generate.bass_corner_hz(f, m + 5.0, f_lo=100.0)
        # -3 dB from the level at 1 kHz, near the filter corner
        self.assertAlmostEqual(float(np.interp(c, f, m)) - m_ref, -3.0, places=2)
        self.assertTrue(295.0 < c < 305.0)
        # A dip between the corner and 1 kHz does not move it
        self.assertAlmostEqual(generate.bass_corner_hz(f, self._response(f, 300.0, 600.0),
                                                       f_lo=100.0), c, delta=1.0)
        # Already flat at the lowest measured frequency
        self.assertIsNone(generate.bass_corner_hz(f, self._response(f, 30.0), f_lo=100.0))

    def test_auto_bass(self):
        f = np.geomspace(100, 20000, 500)
        bass = generate.auto_bass(generate.Measurement(f, self._response(f, 400.0)))
        self.assertAlmostEqual(bass.fit_from, round(bass.corner / 2))
        self.assertAlmostEqual(bass.highpass, round(bass.corner / 4))
        self.assertTrue(200 < bass.fit_from < 220)
        self.assertTrue(95 < bass.highpass < 110)
        self.assertIn("two octaves under the bass -3 dB point", bass.describe())
        # The fit does not start under the lowest measured frequency, the
        # high-pass may be under it
        bass = generate.auto_bass(generate.Measurement(f, self._response(f, 150.0)))
        self.assertEqual(bass.fit_from, 100.0)
        self.assertAlmostEqual(bass.highpass, round(bass.corner / 4))
        # Not 3 dB down at the lowest measured frequency: the default high-pass
        bass = generate.auto_bass(generate.Measurement(f, self._response(f, 30.0)))
        self.assertIsNone(bass.corner)
        self.assertEqual((bass.fit_from, bass.highpass), (100.0, generate.DEFAULT_HIGHPASS_HZ))
        self.assertIn("no bass -3 dB point", bass.describe())
        # The corner is at most 1 kHz, the fit start at most 500 Hz
        bass = generate.auto_bass(generate.Measurement(f, self._response(f, 5000.0)))
        self.assertTrue(bass.corner <= 1000.0 and bass.fit_from <= 500.0)
