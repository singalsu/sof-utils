# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the sof-eq command line interface."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq.cli import main  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def _done(rc=0, out=b"", err=b""):
    import subprocess
    return subprocess.CompletedProcess([], rc, out, err)


class TestCli(unittest.TestCase):
    def test_dry_run_exit_status(self):
        from sof_eq import devices
        from sof_eq.target import Target
        pcm = devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")
        mic = devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")
        with tempfile.TemporaryDirectory() as d:
            for spk, umm, rc in ((pcm, mic, 0), (None, None, 1)):
                with mock.patch.object(Target, "run", return_value=_done()), \
                        mock.patch.object(devices, "pick_speaker", return_value=spk), \
                        mock.patch.object(devices, "pick_mic", return_value=umm), \
                        mock.patch.object(devices, "dmi", return_value=("ACME", "LAPTOP-1")), \
                        mock.patch.object(devices, "probe_capture", return_value=("S16_LE", 1)), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["measure", "--dry-run", "--dir", d]), rc)

    def test_unsupported_capture_format(self):
        from sof_eq import devices
        from sof_eq.target import Target
        pcm = devices.Pcm(0, 0, "sofhdadsp", "sof-hda-dsp", "HDA Analog")
        mic = devices.Pcm(2, 0, "UMM6", "UMM-6", "USB Audio")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Target, "run", return_value=_done()) as run, \
                mock.patch.object(devices, "pick_speaker", return_value=pcm), \
                mock.patch.object(devices, "pick_mic", return_value=mic), \
                mock.patch.object(devices, "dmi", return_value=("ACME", "LAPTOP-1")), \
                mock.patch.object(devices, "probe_capture", return_value=(None, 2)), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["measure", "--dry-run", "--dir", d]), 1)
        self.assertIn("use --rec-fmt", err.getvalue())
        # The device lists are read in the C locale
        self.assertEqual(run.call_args_list[0][0][0], ["env", "LC_ALL=C", "aplay", "-l"])

    def test_pcm_list_failure(self):
        from sof_eq import devices
        from sof_eq.target import Target, TargetError
        # An SSH failure is an error, not an empty list
        with mock.patch.object(Target, "run",
                               return_value=_done(255, err=b"ssh: connect to host dut: refused")):
            with self.assertRaisesRegex(TargetError, "refused"):
                devices.list_pcms(Target("dut"), "aplay")
        # No sound cards is an empty list
        with mock.patch.object(Target, "run", return_value=_done(
                1, err=b"aplay: device_list:277: no soundcards found...")):
            self.assertEqual(devices.list_pcms(Target(), "aplay"), [])
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(Target, "run", return_value=_done(127, err=b"aplay: not found")), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["measure", "--dry-run", "--dir", d]), 1)
        self.assertIn("aplay: not found", err.getvalue())

    def test_gui_without_pygobject(self):
        with mock.patch.dict(sys.modules, {"sof_eq.gui": None}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["gui"]), 1)
        self.assertIn("needs PyGObject", err.getvalue())

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as cm:
                main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("design", out.getvalue())

    def test_default_starts_gui(self):
        try:
            from sof_eq import gui
        except (ImportError, ValueError):
            self.skipTest("GTK4 PyGObject is not available")
        with mock.patch.object(gui, "display_available", return_value=True), \
                mock.patch.object(gui, "run_gui", return_value=0) as run:
            self.assertEqual(main([]), 0)
        run.assert_called_once_with()

    def test_default_without_display_shows_help(self):
        try:
            from sof_eq import gui
        except (ImportError, ValueError):
            gui = None
        with contextlib.redirect_stdout(io.StringIO()) as out:
            if gui is None:
                self.assertEqual(main([]), 0)
            else:
                with mock.patch.object(gui, "display_available", return_value=False), \
                        mock.patch.object(gui, "run_gui") as run:
                    self.assertEqual(main([]), 0)
                run.assert_not_called()
        self.assertIn("design", out.getvalue())

    def test_selftest_command(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["selftest"]), 0)

    def test_design_command(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                       "--plots", os.path.join(d, "plots"),
                       os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))
            conf = os.path.join(d, "product_configs", "ACME", "LAPTOP-1.conf")
            self.assertTrue(os.path.isfile(conf))
            self.assertTrue(os.path.isfile(os.path.join(d, "product_configs", "ACME",
                                                        "LAPTOP-1-speaker-eq.txt")))
            self.assertEqual(len(os.listdir(os.path.join(d, "plots"))), 4)


    def test_design_limits_the_correction_for_a_built_in_mic(self):
        # A measurement that rises in the treble as with a microphone in the
        # laptop lid is corrected up to 2 kHz only, unless --correct-up-to
        import numpy as np
        x = np.loadtxt(os.path.join(DATA, "mls_synthetic_speaker.txt"), delimiter=",",
                       comments="#")
        x[:, 1:] += np.interp(np.log(x[:, :1]), np.log([1, 2000, 10000, 1e5]), [0, 0, 20, 20])
        with tempfile.TemporaryDirectory() as d:
            lid = os.path.join(d, "mls-acme_laptop_1_dmic.txt")
            np.savetxt(lid, x, delimiter=", ", fmt="%.3f")
            with contextlib.redirect_stdout(io.StringIO()) as so:
                rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                           lid])
            self.assertIn(rc, (0, 1))
            self.assertIn("laptop lid", so.getvalue())
            self.assertIn("Correct up to: 2000 Hz", so.getvalue())
            with open(os.path.join(d, "product_configs", "ACME", "LAPTOP-1.conf")) as fh:
                self.assertIn("correction     = [-, 2000] Hz", fh.read())
            with contextlib.redirect_stdout(io.StringIO()) as so:
                main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                      "--correct-up-to", "4000", lid])
            self.assertNotIn("Correct up to", so.getvalue())

    def test_design_names_from_the_measurements(self):
        import numpy as np
        from sof_eq import measure, mls
        resp = mls.read_response_txt(os.path.join(DATA, "mls_synthetic_speaker.txt"))
        res = measure.MeasureResult(resp, np.zeros((100, 1)))
        with tempfile.TemporaryDirectory() as d:
            m1 = measure.save_result(res, d, "acme_laptop_1_umm_6", vendor="ACME",
                                     product="LAPTOP-1")[0]
            m2 = measure.save_result(res, d, "acme_laptop_1_umm_6-2")[0]
            out = os.path.join(d, "out")
            with contextlib.redirect_stdout(io.StringIO()) as so:
                rc = main(["design", "--out", out, m1, m2])
            self.assertIn(rc, (0, 1))
            self.assertIn("DMI          : ACME / LAPTOP-1 (from the measurement file)",
                          so.getvalue())
            self.assertRegex(so.getvalue(), r"Bass -3 dB   : \d+ Hz\nIIR fit from : \d+ Hz\n"
                                            r"High-pass    : \d+ Hz")
            self.assertTrue(os.path.isfile(os.path.join(out, "product_configs", "ACME",
                                                        "LAPTOP-1.conf")))
            # Measurements of different devices need the names
            m3 = measure.save_result(res, d, "other", vendor="Other", product="X")[0]
            with contextlib.redirect_stderr(io.StringIO()) as se:
                self.assertEqual(main(["design", "--out", out, m1, m3]), 2)
            self.assertIn("different devices", se.getvalue())
            # Without any names
            m4 = measure.save_result(res, os.path.join(d, "x"), "y")[0]
            with contextlib.redirect_stderr(io.StringIO()) as se:
                self.assertEqual(main(["design", "--out", out, m4]), 2)
            self.assertIn("use --vendor and --product", se.getvalue())

    def test_design_from_design_data(self):
        # The settings of an EQ design data file repeat its design, the
        # options given replace them
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out",
                       os.path.join(d, "a"), "--n-bq", "2", "--max-boost", "6",
                       "--correct-up-to", "5000", "--fir-length", "31",
                       os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))
            data = os.path.join(d, "a", "product_configs", "ACME", "LAPTOP-1-speaker-eq.txt")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(["design", "--out", os.path.join(d, "b"), data])
            self.assertIn(rc, (0, 1))
            self.assertIn(f"Settings     : from {data}", out.getvalue())
            for sub in ("ipc4/eq_iir/speaker_acme_laptop_1_iir.bin",
                        "ipc4/eq_fir/speaker_acme_laptop_1_fir.bin",
                        "product_configs/ACME/LAPTOP-1-speaker-eq.txt"):
                with open(os.path.join(d, "a", sub), "rb") as a, \
                        open(os.path.join(d, "b", sub), "rb") as b:
                    if sub.endswith(".bin"):
                        self.assertEqual(a.read(), b.read(), sub)
                    else:
                        # The same settings and data, the averaged file differs
                        self.assertEqual([x for x in a if b"Averaged" not in x and
                                          b"mls_synthetic" not in x and b"-eq.txt" not in x],
                                         [x for x in b if b"Averaged" not in x and
                                          b"mls_synthetic" not in x and b"-eq.txt" not in x])
            with contextlib.redirect_stdout(io.StringIO()):
                rc = main(["design", "--out", os.path.join(d, "c"), "--n-bq", "1", data])
            with open(os.path.join(d, "c", "product_configs", "ACME",
                                   "LAPTOP-1-speaker-eq.txt"), encoding="utf-8") as fh:
                text = fh.read()
        self.assertIn("# sof-eq fitted_biquads: 1 ", text)
        self.assertIn("# sof-eq max_boost_db: 6 ", text)
        self.assertIn("# sof-eq correct_up_to_hz: 5000 ", text)
        self.assertIn("# sof-eq fir_length: 31 ", text)

    def test_design_target_lowpass(self):
        from sof_eq.generate import base_design, load_measurement
        from sof_eq.parametric import PEQ_LP2
        meas = load_measurement([os.path.join(DATA, "mls_synthetic_speaker.txt")],
                                verbose=False)
        self.assertEqual(base_design(meas).parametric_target_response[1], [PEQ_LP2, 10000, 0, 0])
        self.assertEqual(base_design(meas, lowpass=16000).parametric_target_response[1][1],
                         16000)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                       "--lowpass", "16000", os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))

    def test_max_boost(self):
        # 8 dB by default, the experts can take a larger loudness loss
        from sof_eq.cli import _resolve_design_args, build_parser
        meas = [os.path.join(DATA, "mls_synthetic_speaker.txt")]
        args = build_parser().parse_args(["design"] + meas)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(_resolve_design_args(args, meas), {})
        self.assertEqual(args.max_boost, 8.0)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                       "--max-boost", "12", os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))
        with contextlib.redirect_stderr(io.StringIO()) as se:
            self.assertEqual(main(["design", "--vendor", "A", "--product", "B",
                                   "--max-boost", "-1",
                                   os.path.join(DATA, "mls_synthetic_speaker.txt")]), 2)
        self.assertIn("must not be negative", se.getvalue())

    def test_design_highpass_only(self):
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                           "--n-bq", "0", "--fir-length", "0",
                           os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))
            self.assertIn("FIR: pass-through, the FIR length is 0", out.getvalue())
            self.assertIn("crest factor 3,", out.getvalue())
            self.assertIn("loudness change", out.getvalue())
            with contextlib.redirect_stderr(io.StringIO()) as err:
                rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                           "--fir-length", "16", os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertEqual(rc, 2)
            self.assertIn("odd and at least 15", err.getvalue())

    def test_design_tarball_command(self):
        import tarfile
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as root:
            # The product config installed on this machine, with the EQ of
            # another endpoint, is merged into the tarball
            conf = os.path.join(root, "product_configs", "ACME", "LAPTOP-1.conf")
            os.makedirs(os.path.dirname(conf))
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write("# sof-eq headphone EQ begin\n"
                         'Define.PostMixerAnalogPlaybackHeadphoneIirBlob "hp.bin"\n'
                         "# sof-eq headphone EQ end\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main(["design", "--vendor", "ACME", "--product", "LAPTOP-1", "--out", d,
                           "--tarball", "--blob-root", root, "--plots",
                           os.path.join(d, "plots"),
                           os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertIn(rc, (0, 1))
            self.assertEqual(sorted(os.listdir(d)),
                             ["plots", "sof-ctl", "speaker_acme_laptop_1_ucm2.tar.gz"])
            self.assertEqual(len(os.listdir(os.path.join(d, "plots"))), 4)
            self.assertIn(f"Merging with {conf}", out.getvalue())
            self.assertIn("sudo tar -xzf", out.getvalue())
            with tarfile.open(os.path.join(d, "speaker_acme_laptop_1_ucm2.tar.gz")) as tar:
                text = tar.extractfile("product_configs/ACME/LAPTOP-1.conf").read().decode()
                self.assertIn("ipc4/eq_iir/speaker_acme_laptop_1_iir.bin", tar.getnames())
                self.assertIn("product_configs/ACME/LAPTOP-1-speaker-eq.txt", tar.getnames())
        self.assertIn("HeadphoneIirBlob", text)
        self.assertIn("SpeakerIirBlob", text)
        # A bad vendor stops before the design and writes nothing
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()):
            rc = main(["design", "--vendor", "../x", "--product", "LAPTOP-1", "--out", d,
                       "--tarball", os.path.join(DATA, "mls_synthetic_speaker.txt")])
            self.assertEqual(rc, 1)
            self.assertEqual(os.listdir(d), [])


if __name__ == "__main__":
    unittest.main()
