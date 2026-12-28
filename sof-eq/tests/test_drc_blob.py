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
