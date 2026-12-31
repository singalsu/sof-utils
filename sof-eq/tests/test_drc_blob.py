# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the DRC and multiband DRC blobs and their UCM2 outputs.

The reference blobs in data/ are exported by the SOF Octave tools
sof_example_drc.m and sof_example_multiband_drc.m (SOF tools/ctl/ipc4).
"""

import contextlib
import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq import drc_blob as db  # noqa: E402
from sof_eq import drc_design as dd  # noqa: E402
from sof_eq import thd, ucm_conf  # noqa: E402
from sof_eq.cli import main  # noqa: E402
from sof_eq.drc_design import Band  # noqa: E402
from sof_eq.target import Target  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def read(name):
    with open(os.path.join(DATA, name), "rb") as fh:
        return fh.read()


def words(b):
    return list(struct.unpack(f"<{len(b) // 4}i", b))


def bass_limited():
    """A ThdResult of a speaker limited at -18 dBFS under 400 Hz."""
    levels = [-30.0 + 3 * i for i in range(11)]
    pts = []
    for f in thd.band_freqs(100, 10000):
        for lv in levels:
            if f < 400 and lv > -18:
                pts.append(thd.ThdPoint(f, lv, thd.FAIL, 0.1, 0.1))
                break
            pts.append(thd.ThdPoint(f, lv, thd.PASS, 0.01, 0.01))
    return thd.ThdResult(thd.band_freqs(100, 10000), levels, 3.0, "thdn", pts,
                         vendor="ACME", product="LAPTOP-1")


class TestOctaveBlobs(unittest.TestCase):
    def test_drc_speaker_default(self):
        # sof_example_drc.m 'speaker_default'
        band = Band(True, 0.0, -30.0, 20.0, 10.0, 3.0, release=0.25)
        self.assertEqual(db.pack_drc_blob(band), read("sof_drc_speaker_default.bin"))

    def test_mbdrc_default(self):
        # sof_example_multiband_drc.m 'default', enable_bands = [1 2 3 0]
        bands = [Band(e, f, -30.0, 20.0, 10.0, 0.0) for e, f in ((1, 0), (2, 2000), (3, 8000))]
        self.assertEqual(db.pack_mbdrc_blob(bands, [2000.0, 8000.0], enable_emp_deemp=True),
                         read("sof_mbdrc_default.bin"))

    def test_mbdrc_passthrough(self):
        bands = [Band(False, f, -30.0, 20.0, 10.0, 0.0) for f in (0, 2000)]
        self.assertEqual(db.pack_mbdrc_blob(bands, [2000.0]), read("sof_mbdrc_passthrough.bin"))

    def test_quant(self):
        self.assertEqual(db.quant(0.5, 16, 14), 8192)
        self.assertEqual(db.quant(-2.5 / 2 ** 14, 16, 14), -3)   # half away from zero
        self.assertEqual(db.quant(5.0, 16, 14), 32767)
        self.assertEqual(db.quant(-5.0, 16, 14), -32768)


class TestMbdrcLayout(unittest.TestCase):
    def test_four_bands(self):
        bands = [Band(True, f, -20.0) for f in (0, 200, 1000, 5000)]
        w = words(db.pack_mbdrc_blob(bands, [200.0, 1000.0, 5000.0]))[10:]   # past headers
        self.assertEqual(w[0], 4 * len(w))
        self.assertEqual(w[1:3], [4, 0])
        n_xo = db.NUM_XOVER_BIQUADS * db.BIQUAD_WORDS
        n_emp = 2 * db.NUM_EMP_BIQUADS * db.BIQUAD_WORDS
        self.assertEqual(len(w), db.MBDRC_HEADER_WORDS + n_emp + n_xo
                         + 4 * db.DRC_CONFIG_WORDS)
        # Three different crossover stages, LP0 at 200 Hz first
        xo = w[db.MBDRC_HEADER_WORDS + n_emp:][:n_xo]
        self.assertEqual(xo[:7], db._xover_biquad(200.0, 48000, False))
        self.assertEqual(xo[14:21], db._xover_biquad(1000.0, 48000, False))
        self.assertEqual(xo[21:28], db._xover_biquad(1000.0, 48000, True))

    def test_three_bands_stage_frequencies(self):
        xo = db.crossover_words([300.0, 3000.0])
        self.assertEqual(xo[14:21], xo[28:35])     # stages 1 and 2 at fc_high
        self.assertEqual(xo[14:21], db._xover_biquad(3000.0, 48000, False))
        self.assertEqual(db.crossover_words([500.0])[14:], db._FLAT * 4)


class TestOutputs(unittest.TestCase):
    def test_write_outputs(self):
        prop = dd.propose(bass_limited())
        with tempfile.TemporaryDirectory() as d:
            files = db.write_outputs(prop, "ACME", "LAPTOP-1", "speaker", d, "/blobs")
            rel = sorted(os.path.relpath(f, d) for f in files)
            self.assertEqual(rel, [
                "ipc4/drc/speaker_acme_laptop_1_drc.bin",
                "ipc4/multiband_drc/speaker_acme_laptop_1_mbdrc.bin",
                "product_configs/ACME/LAPTOP-1-speaker-drc.csv",
                "product_configs/ACME/LAPTOP-1.conf",
                "sof-ctl/drc/speaker_acme_laptop_1_drc.txt",
                "sof-ctl/multiband_drc/speaker_acme_laptop_1_mbdrc.txt"])
            with open(os.path.join(d, "product_configs/ACME/LAPTOP-1.conf")) as fh:
                conf = fh.read()
            with open(os.path.join(d, "ipc4/multiband_drc/speaker_acme_laptop_1_mbdrc.bin"),
                      "rb") as fh:
                self.assertEqual(fh.read(), db.design_blob(prop.recommended))
        self.assertIn('Define.PostMixerSpeakerPlaybackDrcBlob '
                      '"/blobs/ipc4/drc/speaker_acme_laptop_1_drc.bin"', conf)
        self.assertIn("Define.PostMixerAnalogPlaybackSpeakerMbdrcBlob", conf)
        self.assertTrue(conf.startswith("# sof-eq speaker DRC begin"))

    def test_drc_data_reproduces_the_design(self):
        # The DRC design data has the measurement, the settings and the EQ
        # response, a design from them gives the same blobs
        import numpy as np
        from sof_eq import drc_data
        f = np.geomspace(20.0, 20000.0, 400)
        opt = dd.DesignOptions(margin_db=1.5, boost_db=4.0, knee=8.0, ratio=6.0,
                               notch=False, max_reduction_db=10.0, volume="sw",
                               eq_loss_db=4.321, eq_f=f,
                               eq_db=-4.0 - 3.0 * np.exp(-((np.log(f / 300.0)) ** 2)),
                               eq_source="x_iir.bin, x_fir.bin, programme level loss")
        prop = dd.propose(bass_limited(), opt, bands=2)
        with tempfile.TemporaryDirectory() as d:
            files = db.write_outputs(prop, "Dell Inc.", "Precision 5490", "speaker", d,
                                     "/blobs")
            fn = os.path.join(d, "product_configs", "Dell Inc.",
                              "Precision 5490-speaker-drc.csv")
            self.assertIn(fn, files)
            with open(fn, encoding="utf-8") as fh:
                text = fh.read()
            # The measurement file of the thd command, with the DMI names and
            # the volume control of the design
            res = thd.read_csv(fn)
        self.assertEqual((res.vendor, res.product, res.volume),
                         ("Dell Inc.", "Precision 5490", "sw"))
        self.assertEqual([(p.freq, p.level_db, p.status) for p in res.points],
                         [(p.freq, p.level_db, p.status) for p in bass_limited().points])
        settings, eq_f, eq_db = {}, [], []
        for line in text.splitlines():
            if line.startswith("# sof-eq drc eq_response: "):
                fi, di = line.split(": ")[1].split()
                eq_f.append(float(fi))
                eq_db.append(float(di))
            elif line.startswith("# sof-eq drc ") and ": " in line:
                name, _, rest = line[len("# sof-eq drc "):].partition(": ")
                settings[name] = rest.split()[0]
        self.assertEqual(settings, {
            "endpoint": "speaker", "bands": "2", "margin_db": "1.5", "boost_db": "4",
            "max_reduction_db": "10", "knee_db": "8", "ratio": "6", "ignore_db": "40",
            "notch": "no", "input": "programme", "band_tol_db": "1", "eq_loss_db": "4.321"})
        self.assertIn("# EQ in front of the DRC: x_iir.bin, x_fir.bin, programme level loss",
                      text)
        again = dd.propose(res, dd.DesignOptions(margin_db=1.5, boost_db=4.0, knee=8.0,
                                                 ratio=6.0, notch=False,
                                                 max_reduction_db=10.0, eq_loss_db=4.321,
                                                 eq_f=eq_f, eq_db=eq_db), bands=2)
        for a, b in zip(db.output_designs(prop), db.output_designs(again)):
            self.assertEqual(db.design_blob(a), db.design_blob(b))
        # Without an EQ and with the recommended number of bands
        prop = dd.propose(bass_limited())
        text = drc_data.drc_data_text(prop, "ACME", "LAPTOP-1", "speaker")
        self.assertIn("# sof-eq drc bands: auto ", text)
        self.assertIn("# sof-eq drc eq_loss_db: none ", text)
        self.assertNotIn("eq_response", text)

    def test_single_band_recommended_writes_best_multiband(self):
        prop = dd.propose(bass_limited(), bands=1)
        single, multi = db.output_designs(prop)
        self.assertEqual(single.num_bands, 1)
        self.assertEqual(multi, min((d for d in prop.designs if d.num_bands > 1),
                                    key=lambda d: d.unused_db))

    def test_eq_and_drc_sections_coexist(self):
        eq = "# sof-eq speaker EQ begin\nDefine.PostMixerSpeakerPlaybackIirBlob \"a\"\n" \
             "# sof-eq speaker EQ end\n"
        drc = "Define.PostMixerSpeakerPlaybackDrcBlob \"b\"\n"
        merged = ucm_conf.merge_product_conf(eq, "speaker", drc, section="DRC")
        self.assertIn("IirBlob \"a\"", merged)
        self.assertIn("# sof-eq speaker DRC begin", merged)
        # A new DRC section replaces the old one and keeps the EQ
        again = ucm_conf.merge_product_conf(merged, "speaker",
                                            drc.replace('"b"', '"c"'), section="DRC")
        self.assertNotIn('"b"', again)
        self.assertIn('DrcBlob "c"', again)
        self.assertIn('IirBlob "a"', again)
        # And a new EQ section keeps the DRC
        eq2 = ucm_conf.merge_product_conf(again, "speaker",
                                          "Define.PostMixerSpeakerPlaybackIirBlob \"d\"\n")
        self.assertIn('DrcBlob "c"', eq2)
        self.assertIn('IirBlob "d"', eq2)
        self.assertNotIn('IirBlob "a"', eq2)


class FakeCard(Target):
    """amixer and sof-ctl of a SoundWire card with an MBDRC."""

    def __init__(self):
        super().__init__()
        self.cmds = []

    def run(self, cmd, check=True, input_bytes=None, timeout=None):
        self.cmds.append(list(cmd))
        out = ""
        if cmd[:1] == ["mktemp"]:
            out = "/tmp/sof-eq-test\n"
        elif cmd[:1] == ["amixer"] and "controls" in cmd:
            out = ("numid=50,iface=MIXER,name='Post Mixer Speaker Playback MBDRC bytes'\n"
                   "numid=51,iface=MIXER,name='Post Mixer Speaker Playback MBDRC switch'\n"
                   "numid=42,iface=MIXER,name='Microphone Capture DRC bytes'\n")
        return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")


class TestApply(unittest.TestCase):
    def test_apply_mbdrc(self):
        tgt = FakeCard()
        prop = dd.propose(bass_limited())
        n = db.apply_blobs(tgt, 0, prop, log=lambda s: None)
        self.assertEqual(n, 1)
        sofctl = [c for c in tgt.cmds if c[0] == "sof-ctl"]
        self.assertEqual(len(sofctl), 1)
        self.assertIn("name=Post Mixer Speaker Playback MBDRC bytes", sofctl[0])
        sw = [c for c in tgt.cmds if c[0] == "amixer" and "cset" in c]
        self.assertEqual(sw[0][-2:], ["iface=MIXER,name=Post Mixer Speaker Playback MBDRC "
                                      "switch", "on"])
        # The microphone DRC is not touched
        self.assertFalse(any("Microphone" in " ".join(c) for c in sofctl + sw))


class TestCli(unittest.TestCase):
    def test_eq_and_drc_tarballs(self):
        import tarfile
        meas = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                            "mls_synthetic_speaker.txt")

        def extract(path, root):
            with tarfile.open(path) as tar:
                tar.extractall(root, filter="data") if hasattr(tarfile, "data_filter") \
                    else tar.extractall(root)

        def tree(root):
            return sorted(os.path.relpath(os.path.join(dp, f), root)
                          for dp, _dn, fs in os.walk(root) for f in fs)

        with tempfile.TemporaryDirectory() as d:
            csv = thd.save_result(bass_limited(), d, "x")[0]
            out_dir, root = os.path.join(d, "export"), os.path.join(d, "root")
            os.makedirs(root)
            design = ["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", out_dir,
                      "--tarball", "--blob-root", root, meas]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertIn(main(design), (0, 1))
                self.assertEqual(main(["drc", csv, "--out", out_dir, "--tarball",
                                       "--blob-root", root]), 0)
            # The EQ of the first export is found and merged
            self.assertIn("speaker_acme_laptop_1_iir.txt", out.getvalue())
            eq_tar = os.path.join(out_dir, "speaker_acme_laptop_1_ucm2.tar.gz")
            drc_tar = os.path.join(out_dir, "speaker_acme_laptop_1_drc_ucm2.tar.gz")
            self.assertIn(f"Merging with {eq_tar}", out.getvalue())
            self.assertIn("sudo tar -xzf", out.getvalue())
            self.assertFalse(os.path.exists(os.path.join(out_dir, "ipc4")))
            # The newest tarball alone has both, and so have both extracted
            # in the export order
            for tars in ([drc_tar], [eq_tar, drc_tar]):
                with tempfile.TemporaryDirectory() as r:
                    for t in tars:
                        extract(t, r)
                    self.assertEqual(tree(r), [
                        "ipc4/drc/speaker_acme_laptop_1_drc.bin",
                        "ipc4/eq_fir/speaker_acme_laptop_1_fir.bin",
                        "ipc4/eq_iir/speaker_acme_laptop_1_iir.bin",
                        "ipc4/multiband_drc/speaker_acme_laptop_1_mbdrc.bin",
                        "product_configs/ACME/LAPTOP-1-speaker-drc.csv",
                        "product_configs/ACME/LAPTOP-1-speaker-eq.txt",
                        "product_configs/ACME/LAPTOP-1.conf"])
                    with open(os.path.join(r, "product_configs/ACME/LAPTOP-1.conf")) as fh:
                        text = fh.read()
                    self.assertEqual(text.count("# sof-eq speaker EQ begin"), 1)
                    self.assertEqual(text.count("# sof-eq speaker DRC begin"), 1)
                    self.assertIn("SpeakerIirBlob", text)
                    self.assertIn("SpeakerDrcBlob", text)
            # A new EQ export keeps the DRC of the other tarball
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIn(main(design), (0, 1))
            with tempfile.TemporaryDirectory() as r:
                extract(eq_tar, r)
                self.assertIn("ipc4/drc/speaker_acme_laptop_1_drc.bin", tree(r))
                with open(os.path.join(r, "product_configs/ACME/LAPTOP-1.conf")) as fh:
                    self.assertEqual(fh.read().count("# sof-eq speaker DRC begin"), 1)

    def test_drc_writes_blobs(self):
        with tempfile.TemporaryDirectory() as d:
            csv = thd.save_result(bass_limited(), d, "x")[0]
            out_dir = os.path.join(d, "ucm")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--out", out_dir]), 0)
            self.assertTrue(os.path.isfile(os.path.join(
                out_dir, "ipc4/drc/speaker_acme_laptop_1_drc.bin")))
            self.assertIn("To install", out.getvalue())
            # Without the DMI names nothing is written
            res = bass_limited()
            res.vendor = res.product = ""
            csv = thd.save_result(res, d, "y")[0]
            out2 = os.path.join(d, "ucm2")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--out", out2]), 0)
            self.assertFalse(os.path.exists(out2))
            self.assertIn("use --vendor and --product", out.getvalue())


if __name__ == "__main__":
    unittest.main()


def write_eq(root, base, iir_gain=0.5):
    """A flat EQ of the IIR gain and a pass-through FIR in the sof-eq tree."""
    from sof_eq import blob as eqblob
    from sof_eq.prep import pass_blobs
    resp = [1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 2 ** 30, 0, int(iir_gain * 2 ** 14)]
    iir = eqblob.pack_iir_blob(2, 1, [0, 0], resp)
    fir = pass_blobs()[1]
    eqblob.write_bin(os.path.join(root, "ipc4", "eq_iir", f"{base}_iir.bin"), iir)
    eqblob.write_bin(os.path.join(root, "ipc4", "eq_fir", f"{base}_fir.bin"), fir)


class TestEq(unittest.TestCase):
    def test_drc_from_drc_data(self):
        # The settings and the EQ of the DRC design data repeat its design,
        # the options given replace them
        from sof_eq import drc_data
        base = "speaker_acme_laptop_1"

        def blobs(root):
            out = []
            for k, n in (("drc", "drc"), ("multiband_drc", "mbdrc")):
                with open(os.path.join(root, "ipc4", k, f"{base}_{n}.bin"), "rb") as fh:
                    out.append(fh.read())
            return out

        def run(*argv):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc"] + list(argv)), 0)
            return out.getvalue()

        with tempfile.TemporaryDirectory() as d:
            csv = thd.save_result(bass_limited(), d, "x")[0]
            out1 = os.path.join(d, "out1")
            write_eq(out1, base, 0.5)
            run(csv, "--out", out1, "--bands", "2", "--margin", "1.5", "--knee", "6",
                "--no-notch")
            data = drc_data.drc_data_path(out1, "ACME", "LAPTOP-1", "speaker")
            first = blobs(out1)
            settings, eq = drc_data.read_drc_settings(data)
            self.assertEqual((settings["bands"], settings["margin_db"], settings["notch"]),
                             (2, 1.5, False))
            self.assertEqual(len(eq[0]), 400)
            self.assertEqual(drc_data.read_drc_settings(csv), ({}, None))
            # Another EQ in the tree: the design data keeps its own
            write_eq(out1, base, 0.25)
            out = run(data, "--out", out1)
            self.assertIn(f"Settings     : from {data}", out)
            self.assertIn("EQ: the response in the design data", out)
            self.assertEqual(blobs(out1), first)
            # Options and EQ blobs given replace the settings
            run(data, "--out", out1, "--margin", "3", "--bands", "3")
            settings, _eq = drc_data.read_drc_settings(data)
            self.assertEqual((settings["bands"], settings["margin_db"], settings["knee_db"]),
                             (3, 3.0, 6.0))
            iir = os.path.join(out1, "ipc4", "eq_iir", f"{base}_iir.bin")
            out = run(data, "--out", out1, "--eq-iir", iir)
            self.assertIn(f"EQ: {iir}", out)
            # A design without an EQ stays without it
            out3 = os.path.join(d, "out3")
            run(csv, "--out", out3, "--no-eq")
            write_eq(out3, base, 0.5)
            out = run(drc_data.drc_data_path(out3, "ACME", "LAPTOP-1", "speaker"), "--out",
                      out3)
            self.assertIn("EQ: none in the design data", out)
            # Bad settings
            with open(data, encoding="utf-8") as fh:
                text = fh.read()
            for old, new in (("drc notch: no ", "drc notch: maybe "),
                             ("drc ratio: 10 ", "drc ratio: inf "),
                             ("drc eq_loss_db: ", "drc eq_loss_db: none #")):
                self.assertIn(old, text)
                bad = os.path.join(d, "bad.csv")
                with open(bad, "w", encoding="utf-8") as fh:
                    fh.write(text.replace(old, new, 1))
                with self.assertRaises(ValueError):
                    drc_data.read_drc_settings(bad)

    def test_load_eq(self):
        from sof_eq import drc_eq
        with tempfile.TemporaryDirectory() as d:
            write_eq(d, "speaker_acme_laptop_1")
            paths = drc_eq.eq_blob_paths(d, "speaker_acme_laptop_1")
            self.assertEqual(len(paths), 2)
            self.assertEqual(drc_eq.eq_blob_paths(d, "speaker_other"), [])
            eq = drc_eq.load_eq(paths)
        self.assertAlmostEqual(eq.loss_db, 6.02, places=2)
        resp = eq.response_db([100.0, 1000.0, 10000.0])
        for v in resp:
            self.assertAlmostEqual(v, -6.02, places=2)
        self.assertIsNone(drc_eq.load_eq([]))

    def test_eq_of_a_tarball_export(self):
        # A --tarball export has only the sof-ctl text blobs in the output
        from sof_eq import blob as eqblob
        from sof_eq import drc_eq
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as t:
            write_eq(t, "speaker_acme_laptop_1")
            for kind in ("iir", "fir"):
                data = eqblob.read_blob_file(os.path.join(t, "ipc4", f"eq_{kind}",
                                                          f"speaker_acme_laptop_1_{kind}.bin"))
                eqblob.write_sofctl_txt(os.path.join(d, "sof-ctl", f"eq_{kind}",
                                                     f"speaker_acme_laptop_1_{kind}.txt"), data)
            paths = drc_eq.eq_blob_paths(d, "speaker_acme_laptop_1")
            self.assertEqual([os.path.basename(p) for p in paths],
                             ["speaker_acme_laptop_1_iir.txt", "speaker_acme_laptop_1_fir.txt"])
            self.assertAlmostEqual(drc_eq.load_eq(paths).loss_db, 6.02, places=2)
            # The binary blobs of the UCM2 tree come first
            write_eq(d, "speaker_acme_laptop_1")
            self.assertTrue(all(p.endswith(".bin")
                                for p in drc_eq.eq_blob_paths(d, "speaker_acme_laptop_1")))

    def test_design_with_eq(self):
        import numpy as np
        opt = dd.DesignOptions(eq_loss_db=6.0, eq_f=[20.0, 20000.0], eq_db=[-6.0, -6.0],
                               boost_db=10.0, input_model="sine", max_reduction_db=0.0)
        self.assertAlmostEqual(opt.total_boost_db, 16.0)
        np.testing.assert_allclose(opt.input_db([100.0, 1000.0]), [-6.0, -6.0])
        # An EQ boost does not raise the DRC input over full scale
        np.testing.assert_allclose(dd.DesignOptions(eq_f=[20.0, 20000.0], eq_db=[3.0, 3.0])
                                   .input_db([100.0]), [0.0])
        prop = dd.propose(bass_limited(), opt, bands=2)
        d = prop.recommended
        self.assertTrue(d.eq)
        self.assertAlmostEqual(d.eq_loss_db, 6.0)
        self.assertLessEqual(d.excess_db, 0.05)
        np.testing.assert_allclose(d.input_db, -6.0)
        # Quiet content: +16 dB in the DRC, +10 dB over the level without the EQ
        for b in d.bands:
            self.assertAlmostEqual(b.coefs().output_db(-60.0), -44.0, places=3)
        self.assertIn("EQ loss 6.0 dB", "\n".join(dd.describe(d)))
        # The full scale output is checked with the DRC input through the EQ
        mags = dd.band_mags(d.f, d.crossovers)
        np.testing.assert_allclose(dd.predict_output(d.bands, mags, d.input_db), d.output_db)

    def test_cli_volume_presets(self):
        res = bass_limited()
        with tempfile.TemporaryDirectory() as d:
            csv = thd.save_result(res, d, "x")[0]
            res.volume = "sw"
            csv_sw = thd.save_result(res, d, "y")[0]
            for argv, want in (([csv], "(not in the measurement, the default), boost +6 dB, "
                                       "max reduction 12 dB"),
                               ([csv_sw], "software, the PipeWire volume or a DSP gain before "
                                          "the DRC (from the measurement), boost +14 dB, "
                                          "max reduction 24 dB"),
                               ([csv_sw, "--volume", "hw"], "(--volume), boost +6 dB"),
                               ([csv_sw, "--boost", "9"], "boost +9 dB, max reduction 24 dB")):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(main(["drc"] + argv + ["--no-blobs", "--no-eq",
                                                            "--bands", "1"]), 0)
                self.assertIn(want, out.getvalue())

    def test_cli_finds_eq(self):
        with tempfile.TemporaryDirectory() as d:
            csv = thd.save_result(bass_limited(), d, "x")[0]
            out_dir = os.path.join(d, "ucm")
            write_eq(out_dir, "speaker_acme_laptop_1")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--out", out_dir, "--no-blobs",
                                       "--input", "sine", "--max-reduction", "0",
                                       "--boost", "10"]), 0)
            self.assertIn("programme level loss 6.0 dB", out.getvalue())
            self.assertIn("boost +16.0 dB (+10.0 dB over the level without the EQ",
                          out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--out", out_dir, "--no-blobs",
                                       "--no-eq"]), 0)
            self.assertNotIn("EQ loss", out.getvalue())
            iir = os.path.join(out_dir, "ipc4", "eq_iir", "speaker_acme_laptop_1_iir.bin")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--no-blobs", "--eq-iir", iir,
                                       "--out", os.path.join(d, "none")]), 0)
            self.assertIn("programme level loss 6.0 dB", out.getvalue())
            # With the speaker response the boost gets the heard loudness
            # loss, a flat EQ loses its gain also through the speaker
            spk = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                               "mls_synthetic_speaker.txt")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["drc", csv, "--out", out_dir, "--no-blobs",
                                       "--speaker-resp", spk]), 0)
            self.assertIn("loudness through the speaker loss 6.0 dB", out.getvalue())

    def test_eq_kind_from_the_option(self):
        # The kind of --eq-iir and --eq-fir is given, not taken from the name
        from sof_eq import drc_eq
        with tempfile.TemporaryDirectory() as d:
            write_eq(d, "x", iir_gain=0.5)
            import shutil
            iir = os.path.join(d, "iir.txt")
            fir = os.path.join(d, "fir.txt")
            shutil.copy(os.path.join(d, "ipc4", "eq_iir", "x_iir.bin"), iir)
            shutil.copy(os.path.join(d, "ipc4", "eq_fir", "x_fir.bin"), fir)
            eq = drc_eq.load_eq_files(iir, fir)
            self.assertIsNotNone(eq.iir)
            self.assertIsNotNone(eq.fir)
            self.assertAlmostEqual(eq.loss_db, 6.02, places=1)
            self.assertIsNone(drc_eq.load_eq_files())

    def test_eq_loss_through_the_speaker(self):
        import numpy as np
        from sof_eq import drc_eq
        with tempfile.TemporaryDirectory() as d:
            write_eq(d, "speaker_acme_laptop_1", iir_gain=0.25)
            eq = drc_eq.load_eq(drc_eq.eq_blob_paths(d, "speaker_acme_laptop_1"))
        self.assertEqual(eq.loss_kind, "programme level")
        f = np.geomspace(20.0, 20000.0, 100)
        drc_eq.with_speaker(eq, f, np.where(f < 300, -40.0, 0.0))
        self.assertEqual(eq.loss_kind, "loudness through the speaker")
        self.assertAlmostEqual(eq.loss_db, 12.04, places=1)


class TestNotchBlob(unittest.TestCase):
    def test_deemphasis_notch(self):
        import numpy as np
        notch = dd.Notch(500.0, -9.0)
        bands = [Band(True, f, -20.0) for f in (0, 1500)]
        w = words(db.pack_mbdrc_blob(bands, [1500.0], notches=[notch]))[10:]
        self.assertEqual(w[1:3], [2, 1])                 # emphasis and de-emphasis on
        emp = w[db.MBDRC_HEADER_WORDS:db.MBDRC_HEADER_WORDS + 14]
        deemp = w[db.MBDRC_HEADER_WORDS + 14:db.MBDRC_HEADER_WORDS + 28]
        self.assertEqual(emp, db._FLAT * 2)
        self.assertEqual(deemp[7:], db._FLAT)
        # The quantized biquad has the notch response
        a2, a1, b2, b1, b0 = (v / 2 ** 30 for v in deemp[:5])
        z = np.exp(-2j * np.pi * 500.0 / 48000)
        h = (b0 + b1 * z + b2 * z * z) / (1 - a1 * z - a2 * z * z)
        self.assertAlmostEqual(20 * np.log10(abs(h)), -9.0, places=2)
        with self.assertRaises(ValueError):
            db.notch_words([notch] * 3)

    def test_design_blob_has_notch(self):
        levels = [-30.0 + 3 * i for i in range(11)]
        pts = []
        for f in thd.band_freqs(100, 10000):
            lim = -18.0 if f < 400 else (-24.0 if f == 1000 else None)
            for lv in levels:
                if lim is not None and lv > lim:
                    pts.append(thd.ThdPoint(f, lv, thd.FAIL, 0.1, 0.1))
                    break
                pts.append(thd.ThdPoint(f, lv, thd.PASS, 0.01, 0.01))
        res = thd.ThdResult(thd.band_freqs(100, 10000), levels, 3.0, "thdn", pts)
        d = dd.propose(res, bands=2).recommended
        self.assertTrue(d.notches)
        self.assertEqual(words(db.design_blob(d))[10:][2], 1)
