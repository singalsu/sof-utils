# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the MLS measurement signal processing and device detection."""

import contextlib
import io
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import octave_ref as ref  # noqa: E402
from sof_eq import devices, mls, prep, wavio  # noqa: E402
from sof_eq.target import Target  # noqa: E402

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

    def test_silent_capture(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(mls.find_test_signal(np.zeros((48000 * 8, 2))))
        _z, ref = mls.test_signal()
        with self.assertRaises(ValueError):
            mls.calc_response(ref, np.zeros((ref.size, 1)))

    def test_mic_on_second_channel(self):
        from sof_eq import measure
        cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                    mic_channels=2)

        def capture(_target, _cfg, wav, _t):
            x, _fs = wavio.decode_wav(wav)
            r = np.zeros((x.shape[0] + 48000, 2))
            r[1000:1000 + x.shape[0], 1] = 0.3 * x[:, 0]
            return r

        with mock.patch.object(measure, "_capture_while_playing", side_effect=capture):
            res = measure.measure(None, cfg, log=lambda s: None)
        self.assertEqual(res.response.labels, ["p1-r2"])
        self.assertTrue(any("channel 1 is silent" in w for w in res.warnings))
        self.assertTrue(np.all(np.isfinite(res.response.m_db)))

    def test_noise_channel_is_not_used(self):
        from sof_eq import measure
        cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                    mic_channels=2)
        rng = np.random.default_rng(3)

        def capture(_target, _cfg, wav, _t):
            x, _fs = wavio.decode_wav(wav)
            r = 1e-3 * rng.standard_normal((x.shape[0] + 48000, 2))
            r[1000:1000 + x.shape[0], 1] += 0.3 * x[:, 0]
            return r

        with mock.patch.object(measure, "_capture_while_playing", side_effect=capture):
            res = measure.measure(None, cfg, log=lambda s: None)
        self.assertEqual(res.response.labels, ["p1-r2"])
        self.assertTrue(any("channel 1 has no test signal" in w for w in res.warnings))

    def test_wav_roundtrip(self):
        x = np.stack([np.linspace(-0.5, 0.5, 100), np.zeros(100)], axis=1)
        for bits in (16, 24, 32):
            y, fs = wavio.decode_wav(wavio.encode_wav(x, 48000, bits))
            self.assertEqual(fs, 48000)
            np.testing.assert_allclose(y, x, atol=2.0 ** (1 - bits))

    def test_wav_24_bit_containers(self):
        import struct
        x = np.array([[0.5, -0.25], [-1.0, 0.125]])
        v = np.round(x * 2**23).astype(np.int64) & 0xFFFFFF

        def wav(bits, block, data):
            fmt = struct.pack("<HHIIHH", 1, 2, 48000, 48000 * block, block, bits)
            body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt + b"data" + struct.pack(
                "<I", len(data)) + data
            return b"RIFF" + struct.pack("<I", len(body)) + body

        s24_le = v.astype("<u4").tobytes()
        s24_3le = b"".join(int(s).to_bytes(3, "little") for s in v.ravel())
        for buf in (wav(32, 6, s24_le), wav(24, 8, s24_le), wav(24, 6, s24_3le)):
            y, fs = wavio.decode_wav(buf)
            self.assertEqual(fs, 48000)
            np.testing.assert_allclose(y, x)

    def test_empty_calibration_is_rejected(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write('"UMM-6 calibration"\n')
        try:
            with self.assertRaises(ValueError):
                mls.read_calibration(fh.name)
        finally:
            os.unlink(fh.name)

    def test_loud_noise_channel_does_not_hide_the_mic(self):
        z, _ref = mls.test_signal()
        rng = np.random.default_rng(4)
        r = np.zeros((z.size + 2 * 48000, 2))
        r[:, 0] = 0.3 * rng.standard_normal(r.shape[0])     # louder than the mic
        r[48000:48000 + z.size, 1] = 0.05 * z
        with contextlib.redirect_stdout(io.StringIO()):
            d = mls.find_test_signal(r)
        self.assertIsNotNone(d)
        self.assertEqual(d, mls.find_test_signal(r[:, 1]))

    def test_capture_saved_with_its_precision(self):
        import tempfile
        from sof_eq import measure
        for fmt, bits in (("S16_LE", 16), ("S24_LE", 32)):
            cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                        mic_channels=1, rec_format=fmt)

            def capture(_target, _cfg, wav, _t):
                x, _fs = wavio.decode_wav(wav)
                r = np.zeros((x.shape[0] + 48000, 1))
                r[1000:1000 + x.shape[0], 0] = 0.3 * x[:, 0]
                return r

            with mock.patch.object(measure, "_capture_while_playing", side_effect=capture):
                res = measure.measure(None, cfg, log=lambda s: None)
            self.assertEqual(res.capture_bits, bits)
            with tempfile.TemporaryDirectory() as d:
                files = measure.save_result(res, d, "x")
                with open(files[1], "rb") as fh:
                    buf = fh.read()
            self.assertEqual(int.from_bytes(buf[34:36], "little"), bits)

    def test_weak_mic_and_noise_channel(self):
        # Correlation peak of the mic about 0.1, of the noise about 0.02
        from sof_eq import measure
        cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                    mic_channels=2)
        rng = np.random.default_rng(5)

        def capture(_target, _cfg, wav, _t):
            x, _fs = wavio.decode_wav(wav)
            r = 0.03 * rng.standard_normal((x.shape[0] + 48000, 2))
            r[1000:1000 + x.shape[0], 1] += 0.01 * x[:, 0]
            return r

        _z, ref = mls.test_signal()
        r = capture(None, None, wavio.encode_wav(np.zeros((10, 1)), 48000, 16), 0)
        self.assertLess(mls.mls_peak(r[:ref.size, 0], ref), 0.03)
        with mock.patch.object(measure, "_capture_while_playing", side_effect=capture), \
                mock.patch.object(mls, "find_test_signal", return_value=1000 + 9600):
            res = measure.measure(None, cfg, log=lambda s: None)
        self.assertEqual(res.response.labels, ["p1-r2"])
        self.assertTrue(any("channel 1 has no test signal" in w for w in res.warnings))

    def test_bad_calibration_fails_before_playback(self):
        from sof_eq import measure
        cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                    mic_channels=1, calibration="/nonexistent/cal.txt")
        with mock.patch.object(measure, "_capture_while_playing") as cap:
            with self.assertRaises(OSError):
                measure.measure(None, cfg, log=lambda s: None)
        cap.assert_not_called()

    def test_calibration_without_overlap_fails_before_playback(self):
        import tempfile
        from sof_eq import measure
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write('"UMM-6"\n30000 1.0\n40000 2.0\n')
        try:
            cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                        mic_channels=1, calibration=fh.name)
            with mock.patch.object(measure, "_capture_while_playing") as cap:
                with self.assertRaisesRegex(ValueError, "does not cover"):
                    measure.measure(None, cfg, log=lambda s: None)
            cap.assert_not_called()
        finally:
            os.unlink(fh.name)

    def test_full_band_calibration_is_applied(self):
        import tempfile
        from sof_eq import measure
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write('"UMM-6"\n20 3.0\n20000 3.0\n')

        def capture(_target, _cfg, wav, _t):
            x, _fs = wavio.decode_wav(wav)
            r = np.zeros((x.shape[0] + 48000, 1))
            r[1000:1000 + x.shape[0], 0] = 0.3 * x[:, 0]
            return r

        try:
            cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                        mic_channels=1, calibration=fh.name)
            with mock.patch.object(measure, "_capture_while_playing", side_effect=capture):
                res = measure.measure(None, cfg, log=lambda s: None)
            self.assertGreater(res.response.f.size, mls.NUM_FREQS - 5)
        finally:
            os.unlink(fh.name)

    def test_playback_device(self):
        from sof_eq import measure
        self.assertEqual(measure.playback_device("hw:0,0"), "plughw:0,0")
        self.assertEqual(measure.playback_device("default"), "default")

    def test_calibration_must_cover_the_alignment(self):
        import tempfile
        from sof_eq import measure
        for rows in ("2000 1.0\n20000 2.0\n", "100 1.0\n500 2.0\n", "100 1.0\n3000 2.0\n"):
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
                fh.write('"UMM-6"\n' + rows)
            try:
                cfg = measure.MeasureConfig(speaker="hw:0,0", mic="hw:2,0", speaker_channels=1,
                                            mic_channels=1, calibration=fh.name)
                with mock.patch.object(measure, "_capture_while_playing") as cap:
                    with self.assertRaises(ValueError):
                        measure.measure(None, cfg, log=lambda s: None)
                cap.assert_not_called()
            finally:
                os.unlink(fh.name)

    def test_align_bin_at_the_last_frequency(self):
        resp = mls.MlsResponse(np.array([100.0, 500.0, 1000.0]),
                               np.array([[1.0], [2.0], [3.0]]))
        np.testing.assert_allclose(resp.aligned()[:, 0], [-2.0, -1.0, 0.0])
        with self.assertRaises(ValueError):
            mls.MlsResponse(np.array([2000.0]), np.zeros((1, 1))).aligned()

    def test_calibration(self):
        resp = mls.MlsResponse(np.array([50.0, 100.0, 1000.0, 30000.0]), np.zeros((4, 1)))
        cal = mls.MicCalibration(np.array([20.0, 20000.0]), np.array([1.0, 3.0]))
        out = mls.apply_calibration(resp, cal)
        self.assertEqual(out.f.size, 3)
        self.assertLess(out.m_db[0, 0], -1.0)


DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


class TestDmi(unittest.TestCase):
    def _save(self, d, meas_id, vendor="", product=""):
        from sof_eq import measure
        resp = mls.read_response_txt(os.path.join(DATA, "mls_synthetic_speaker.txt"))
        res = measure.MeasureResult(resp, np.zeros((100, 1)))
        return measure.save_result(res, d, meas_id, vendor=vendor, product=product)[0]

    def test_names_in_the_measurement_file(self):
        import tempfile
        from sof_eq import measure
        from sof_eq.generate import load_measurement
        with tempfile.TemporaryDirectory() as d:
            path = self._save(d, "dell_inc_precision_5490_umm_6", "Dell Inc.", "Präcision 5490")
            self.assertEqual(measure.read_dmi(path), ("Dell Inc.", "Präcision 5490"))
            self.assertEqual(measure.measurement_dmi(path),
                             ("Dell Inc.", "Präcision 5490", "file"))
            # The comment lines do not change the data
            ref = load_measurement([os.path.join(DATA, "mls_synthetic_speaker.txt")],
                                   verbose=False)
            meas = load_measurement([path], verbose=False)
            np.testing.assert_allclose(meas.f, ref.f)
            np.testing.assert_allclose(meas.m_db, ref.m_db, atol=1e-3)
            np.testing.assert_allclose(mls.read_response_txt(path).f, ref.f)
            # Without the names no comment lines
            plain = self._save(d, "x")
            with open(plain) as fh:
                self.assertFalse(fh.read().startswith("#"))
            self.assertEqual(measure.read_dmi(plain), ("", ""))
            self.assertEqual(measure.read_dmi(os.path.join(d, "missing.txt")), ("", ""))

    def test_names_from_the_file_name(self):
        import tempfile
        from sof_eq import measure
        cands = [("Dell", "Inc Precision"), ("Dell Inc.", "Precision 5490"), ("ACME", "L1")]
        self.assertEqual(measure.dmi_from_name("a/mls-dell_inc_precision_5490_umm_6-2.txt",
                                               cands), ("Dell Inc.", "Precision 5490"))
        self.assertEqual(measure.dmi_from_name("mls-acme_l1.txt", cands), ("ACME", "L1"))
        # A longer product does not match its prefix
        self.assertEqual(measure.dmi_from_name("mls-acme_l10_umm_6.txt", cands), ("", ""))
        self.assertEqual(measure.dmi_from_name("mls-other_umm_6.txt", cands), ("", ""))
        with tempfile.TemporaryDirectory() as d:
            # An earlier measurement without the names, the distortion sweep
            # of the same device has them
            old = self._save(d, "dell_inc_precision_5490_umm_6-6")
            self.assertEqual(measure.measurement_dmi(old), ("", "", ""))
            with open(os.path.join(d, "thd-dell_inc_precision_5490_umm_6.csv"), "w") as fh:
                fh.write("# sof-eq thd: metric=thdn\n# vendor: Dell Inc.\n"
                         "# product: Precision 5490\nfreq_hz\n")
            self.assertEqual(measure.known_dmi(d), [("Dell Inc.", "Precision 5490")])
            self.assertEqual(measure.measurement_dmi(old),
                             ("Dell Inc.", "Precision 5490", "name"))
            self.assertEqual(measure.measurement_dmi(os.path.join(d, "mls-acme_l1.txt"),
                                                     [("ACME", "L1")]), ("ACME", "L1", "name"))

    def test_names_from_exports(self):
        import io
        import tarfile
        import tempfile
        from sof_eq import measure
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as out:
            lenovo = self._save(d, "lenovo_21ajs29m0q_umm_6-14")
            rvp = self._save(d, "intel_corporation_panther_lake_client_platform_umm_6")
            # A UCM2 output tree of an earlier design
            os.makedirs(os.path.join(out, "product_configs", "LENOVO"))
            open(os.path.join(out, "product_configs", "LENOVO", "21AJS29M0Q.conf"), "w").close()
            # A tarball export in the data folder
            with tarfile.open(os.path.join(d, "speaker_x_ucm2.tar.gz"), "w:gz") as tf:
                info = tarfile.TarInfo(
                    "product_configs/Intel Corporation/Panther Lake Client Platform.conf")
                tf.addfile(info, io.BytesIO(b""))
            self.assertEqual(measure.known_dmi(d, out),
                             [("Intel Corporation", "Panther Lake Client Platform"),
                              ("LENOVO", "21AJS29M0Q")])
            self.assertEqual(measure.measurement_dmi(lenovo, dirs=[out]),
                             ("LENOVO", "21AJS29M0Q", "name"))
            self.assertEqual(measure.measurement_dmi(lenovo, dirs=[]), ("", "", ""))
            self.assertEqual(measure.measurement_dmi(rvp, dirs=[])[:2],
                             ("Intel Corporation", "Panther Lake Client Platform"))


UCM_HDA = """Verb.HiFi {
	Device.Speaker {
		Comment Speaker
		Values {
			PlaybackMasterElem Master
			PlaybackMixerElem Speaker
			PlaybackPCM "_ucm0001.hw:sofhdadsp"
			PlaybackVolume "Speaker Playback Volume"
		}
	}
	Device.Headphones {
		Values {
			PlaybackPCM "_ucm0001.hw:sofhdadsp"
		}
	}
}
"""
UCM_SDW = """Verb.HiFi {
	Device.Speaker {
		Comment Speaker
		Values {
			PlaybackCTL "_ucm0001.hw:sofsoundwire"
			PlaybackPCM "_ucm0001.hw:sofsoundwire,2"
		}
	}
	Device.Headphones {
		Values {
			PlaybackMixerElem "rt713 FU05"
		}
	}
}
"""


class TestVolumeKind(unittest.TestCase):
    def test_codec_volume_is_after_the_drc(self):
        self.assertEqual(devices.parse_ucm_volume(UCM_HDA), "hw")

    def test_no_mixer_element_is_the_software_volume(self):
        # The headphone mixer element of another device does not count
        self.assertEqual(devices.parse_ucm_volume(UCM_SDW), "sw")
        self.assertEqual(devices.parse_ucm_volume(UCM_SDW, "headphones"), "hw")

    def test_sof_gain_is_before_the_drc(self):
        text = UCM_SDW.replace("PlaybackCTL", 'PlaybackVolume "Pre Mixer Speaker Playback '
                               'Volume"\n\t\t\tPlaybackCTL', 1)
        self.assertEqual(devices.parse_ucm_volume(text), "sw")
        text = text.replace("PlaybackCTL", "PlaybackMixerElem Speaker\n\t\t\tPlaybackCTL", 1)
        self.assertEqual(devices.parse_ucm_volume(text), "hw")

    def test_unknown_device(self):
        self.assertEqual(devices.parse_ucm_volume(UCM_HDA, "earpiece"), "")
        self.assertEqual(devices.parse_ucm_volume(""), "")

    def test_system_configuration_is_tried(self):
        calls = []

        def run(cmd, check=True):
            calls.append(cmd)
            if cmd[0] == "env":
                return subprocess.CompletedProcess(cmd, 0, UCM_SDW.encode(), b"")
            return subprocess.CompletedProcess(cmd, 1, b"", b"no ucm.conf")
        t = Target()
        with mock.patch.object(t, "run", side_effect=run):
            self.assertEqual(devices.volume_kind(t, 0), "sw")
        self.assertEqual(calls[0], ["alsaucm", "-c", "hw:0", "dump", "text"])
        self.assertEqual(calls[1][1], "ALSA_CONFIG_UCM2=/usr/share/alsa/ucm2")


class TestDevices(unittest.TestCase):
    def test_pick_speaker(self):
        spk = devices.pick_speaker(devices.parse_pcm_list(APLAY_L))
        self.assertEqual((spk.hw, spk.reason), ("hw:0,0", "sof-analog"))
        # "dp" inside "headphone" is not DisplayPort
        pcms = [devices.Pcm(0, 3, "sofhdadsp", "sof-hda-dsp", "HDMI1"),
                devices.Pcm(0, 5, "sofhdadsp", "sof-hda-dsp", "DP2"),
                devices.Pcm(0, 0, "sofsoundwire", "sof-soundwire", "Speaker and Headphone")]
        spk = devices.pick_speaker(pcms)
        self.assertEqual((spk.hw, spk.reason), ("hw:0,0", "speaker"))

    def test_pick_measurement_mic(self):
        mic = devices.pick_mic(devices.parse_pcm_list(ARECORD_L))
        self.assertEqual((mic.hw, mic.reason), ("hw:2,0", "measurement-usb"))
        self.assertEqual(devices.mic_tag(mic, mic.hw), "umm_6")

    def test_probe_prefers_24_bit(self):
        class T:
            def __init__(self, text):
                self.out = text

            def text(self, cmd, check=True):
                return self.out
        hw = "FORMAT:  S16_LE S24_3LE\nCHANNELS: [1 2]\n"
        self.assertEqual(devices.probe_capture(T(hw), "hw:2,0"), ("S24_3LE", 2))
        hw = "FORMAT:  S16_LE S32_LE S24_3LE\nCHANNELS: 1\n"
        self.assertEqual(devices.probe_capture(T(hw), "hw:2,0"), ("S32_LE", 1))
        # A format the WAV decoder cannot handle is not chosen
        self.assertEqual(devices.probe_capture(T("FORMAT:  U8\nCHANNELS: 2\n"), "hw:2,0"),
                         (None, 2))

    def test_probe_runs_in_c_locale(self):
        cmds = []

        class T:
            def text(self, cmd, check=True):
                cmds.append(cmd)
                return ""
        self.assertEqual(devices.probe_capture(T(), "hw:2,0"), ("S16_LE", 1))
        self.assertEqual(cmds[0][:3], ["env", "LC_ALL=C", "arecord"])

    def test_webcam_is_skipped(self):
        pcms = devices.parse_pcm_list(ARECORD_L.replace(
            "card 2: UMM6 [UMM-6], device 0: USB Audio [USB Audio]\n", ""))
        mic = devices.pick_mic(pcms)
        self.assertEqual((mic.hw, mic.reason), ("hw:0,6", "sof-dmic"))



# amixer -c 0 controls of a laptop with HDA analog playback and DMIC
AMIXER_CONTROLS = """numid=41,iface=MIXER,name='Analog Capture IIR Eq'
numid=47,iface=MIXER,name='DMIC0 Capture IIR Eq'
numid=45,iface=MIXER,name='Dmic0 Capture DRC bytes'
numid=46,iface=MIXER,name='Dmic0 Capture DRC switch'
numid=43,iface=MIXER,name='Dmic0 Capture TDFB beam switch'
numid=39,iface=MIXER,name='Post Mixer Analog Playback DRC bytes'
numid=40,iface=MIXER,name='Post Mixer Analog Playback DRC switch'
numid=38,iface=MIXER,name='Post Mixer Analog Playback FIR Eq bytes'
numid=37,iface=MIXER,name='Post Mixer Analog Playback IIR Eq bytes'
"""


class FakeTarget(Target):
    """Target that answers the amixer, sof-ctl and file commands of prep."""

    def __init__(self, controls=AMIXER_CONTROLS, fail=()):
        super().__init__()
        self.controls = controls
        self.fail = list(fail)      # regexes of command lines that fail
        self.files = {}
        self.cmds = []
        self.ntemp = 0

    def run(self, cmd, check=True, input_bytes=None, timeout=None):
        line = " ".join(cmd)
        self.cmds.append(line)
        rc, out = 0, ""
        if any(re.search(f, line) for f in self.fail):
            rc = 1
        elif cmd[0] == "mktemp":
            self.ntemp += 1
            out = f"/tmp/sof-eq-{self.ntemp:08d}\n"
        elif cmd == ["sh", "-c", "command -v sof-ctl"]:
            out = "/usr/local/bin/sof-ctl\n"
        elif cmd[:2] == ["sh", "-c"]:
            self.files[cmd[2].split("> ", 1)[1].strip("'")] = input_bytes
        elif cmd[0] == "rm":
            self.files.pop(cmd[-1], None)
        elif cmd[0] == "amixer" and cmd[-1] == "controls":
            out = self.controls
        elif cmd[0] == "amixer" and "cget" in cmd:
            out = "  : values=on\n"
        elif cmd[0] == "sof-ctl" and "-s" not in cmd:
            out = "Control size is 512.\n"
        if check and rc:
            from sof_eq.target import TargetError
            raise TargetError(f"Command failed ({rc}): {line}")
        return subprocess.CompletedProcess(cmd, rc, out.encode(), b"")


class TestTarget(unittest.TestCase):
    def test_read_file_if_exists(self):
        import tempfile
        from sof_eq.target import TargetError
        t = Target()
        with tempfile.TemporaryDirectory() as d:
            fn = os.path.join(d, "a b.conf")
            self.assertEqual(t.read_file_if_exists(fn), "")
            with open(fn, "w", encoding="utf-8") as fh:
                fh.write("x\n")
            self.assertEqual(t.read_file_if_exists(fn), "x\n")
            # Exists but cannot be read
            with self.assertRaises(TargetError):
                t.read_file_if_exists(d)
            # In a directory that cannot be searched: not taken as missing
            if os.geteuid() != 0:
                os.chmod(d, 0)
                try:
                    with self.assertRaises(TargetError):
                        t.read_file_if_exists(fn)
                finally:
                    os.chmod(d, 0o700)
            # An SSH failure that mentions a missing file is still an error
            with mock.patch.object(Target, "run", return_value=subprocess.CompletedProcess(
                    [], 255, b"", b"Warning: Identity file k: No such file or directory")):
                with self.assertRaises(TargetError):
                    Target("dut").read_file_if_exists(fn)


class TestPrep(unittest.TestCase):
    def test_prep_speaker_and_mic_cards_once(self):
        with mock.patch.object(prep, "prep_passthrough") as pp:
            self.assertEqual(prep.prep_devices(None, ["hw:0,0", "hw:0,6"], log=lambda s: None),
                             [0])
            self.assertEqual(pp.call_count, 1)
            pp.reset_mock()
            self.assertEqual(prep.prep_devices(None, ["hw:0,0", "plughw:2,0", None],
                                               log=lambda s: None), [0, 2])
            self.assertEqual([c.args[1] for c in pp.call_args_list], [0, 2])
            # A PCM without a card number fails before any card is prepped
            pp.reset_mock()
            with self.assertRaises(prep.PrepError):
                prep.prep_devices(None, ["default", "hw:2,0"], log=lambda s: None)
            pp.assert_not_called()

    def test_unique_temp_files_removed(self):
        t = FakeTarget()
        prep.prep_passthrough(t, 0, log=lambda s: None)
        prep.prep_passthrough(t, 0, log=lambda s: None)
        sets = [c.split()[-1] for c in t.cmds if c.startswith("sof-ctl") and " -s " in c]
        self.assertTrue(sets)
        self.assertTrue(all(p.startswith("/tmp/sof-eq-") for p in sets))
        self.assertEqual(len(set(c for c in t.cmds if c.startswith("mktemp"))), 1)
        self.assertEqual(t.ntemp, 4)
        self.assertEqual(t.files, {})

    def test_amixer_uses_hw_device(self):
        # amixer -c N opens sysdefault:N, which UCM may redirect to a remap
        # plugin where elements cannot be looked up by name
        t = FakeTarget()
        prep.prep_passthrough(t, 1, log=lambda s: None)
        prep.set_playback_drc(t, 1, True, log=lambda s: None)
        prep.get_playback_drc(t, 1)
        cmds = [c for c in t.cmds if c.startswith("amixer ")]
        self.assertTrue(any(" cset " in c for c in cmds))
        self.assertTrue(any(" cget " in c for c in cmds))
        self.assertTrue(all(c.startswith("amixer -D hw:1 ") for c in cmds), cmds)

    def test_prep_failure_raises(self):
        t = FakeTarget(fail=[r"^sof-ctl .*Playback IIR Eq bytes -s"])
        with self.assertRaises(prep.PrepError) as cm:
            prep.prep_devices(t, ["hw:0,0"], log=lambda s: None)
        self.assertIn("Post Mixer Analog Playback IIR Eq bytes", str(cm.exception))
        self.assertEqual(t.files, {})
        t = FakeTarget(fail=[r"^amixer .*DRC switch off"])
        with self.assertRaises(prep.PrepError):
            prep.prep_passthrough(t, 0, log=lambda s: None)
        t = FakeTarget(fail=[r"^sof-ctl .*Playback FIR Eq bytes$"])
        with self.assertRaises(prep.PrepError) as cm:
            prep.prep_passthrough(t, 0, log=lambda s: None)
        self.assertIn("Post Mixer Analog Playback FIR Eq bytes", str(cm.exception))
        self.assertEqual(prep.prep_passthrough(FakeTarget(), 0, log=lambda s: None)[0],
                         "Prep: card=hw:0")

    def test_missing_sof_ctl(self):
        # One clear error instead of a failure of each EQ control
        t = FakeTarget(fail=[r"command -v sof-ctl"])
        with self.assertRaises(prep.PrepError) as cm:
            prep.prep_passthrough(t, 0, log=lambda s: None)
        self.assertIn("sof-ctl is not installed on local", str(cm.exception))
        self.assertNotIn("Eq bytes", str(cm.exception))
        self.assertEqual(t.files, {})
        self.assertFalse(any(c.startswith("sof-ctl") for c in t.cmds))
        with self.assertRaises(prep.TargetError) as cm:
            prep.set_playback_eq(t, 0, b"\0" * 64, b"\0" * 64, log=lambda s: None)
        self.assertIn("sof-ctl is not installed", str(cm.exception))
        self.assertEqual(t.files, {})
        # Without EQ bytes controls sof-ctl is not needed
        t = FakeTarget(controls="numid=43,iface=MIXER,name='Post Mixer Analog Playback DRC "
                                "switch'\n", fail=[r"command -v sof-ctl"])
        prep.prep_passthrough(t, 0, log=lambda s: None)

    def test_live_eq_controls(self):
        ctls = prep.list_controls(FakeTarget(), 0)
        self.assertEqual([n for _i, n in prep.playback_controls(ctls)],
                         ["Post Mixer Analog Playback FIR Eq bytes",
                          "Post Mixer Analog Playback IIR Eq bytes"])
        self.assertEqual(prep.eq_bytes_kind("DMIC0 Capture IIR Eq"), "iir")
        self.assertEqual(prep.eq_bytes_kind("Post Mixer Analog Playback FIR Eq bytes"), "fir")
        self.assertIsNone(prep.eq_bytes_kind("Dmic0 Capture DRC bytes"))
        sdw = [(1, "Post Mixer Speaker Playback IIR Eq bytes"),
               (2, "Post Mixer Headphone Playback IIR Eq bytes"),
               (3, "Post Mixer Speaker Playback FIR Eq"),
               (4, "Post Mixer Headphone Playback FIR Eq")]
        self.assertEqual([i for i, _n in prep.playback_controls(sdw)], [1, 3])
        self.assertEqual([i for i, _n in prep.playback_controls(sdw, "headphone")], [2, 4])
        hp_only = [(2, "Post Mixer Headphone Playback IIR Eq bytes")]
        self.assertEqual(prep.playback_controls(hp_only), [])
        # A speaker IIR with a shared FIR: each kind is chosen separately
        mixed = [(1, "Post Mixer Speaker Playback IIR Eq bytes"),
                 (2, "Post Mixer Headphone Playback IIR Eq bytes"),
                 (3, "Post Mixer Analog Playback FIR Eq bytes")]
        self.assertEqual([i for i, _n in prep.playback_controls(mixed)], [1, 3])

    def test_set_playback_eq(self):
        t = FakeTarget()
        n = prep.set_playback_eq(t, 0, b"\0" * 64, b"\0" * 64, log=lambda s: None)
        self.assertEqual(n, 2)
        self.assertEqual(t.files, {})
        t = FakeTarget(fail=[r"^sof-ctl .*Playback FIR Eq bytes -s"])
        with self.assertRaises(prep.TargetError) as cm:
            prep.set_playback_eq(t, 0, b"\0" * 64, b"\0" * 64, log=lambda s: None)
        self.assertIn("Cannot write Post Mixer Analog Playback FIR Eq bytes", str(cm.exception))
        self.assertIn("already written: Post Mixer Analog Playback IIR Eq bytes", str(cm.exception))
        self.assertEqual(t.files, {})

    def test_partial_eq_is_not_applied(self):
        # A speaker IIR without any FIR: nothing is written
        ctls = ("numid=37,iface=MIXER,name='Post Mixer Speaker Playback IIR Eq bytes'\n"
                "numid=40,iface=MIXER,name='Post Mixer Speaker Playback DRC switch'\n")
        t = FakeTarget(controls=ctls)
        with self.assertRaisesRegex(prep.TargetError, "FIR"):
            prep.set_playback_eq(t, 0, b"\0" * 64, b"\0" * 64, log=lambda s: None)
        self.assertFalse(any("-s" in c.split() for c in t.cmds))

    def test_drc_kinds_are_chosen_separately(self):
        ctls = [(1, "Post Mixer Analog Playback DRC switch"),
                (2, "Post Mixer Speaker Playback MULTIBAND_DRC switch"),
                (3, "Post Mixer Headphone Playback MULTIBAND_DRC switch")]
        self.assertEqual([i for i, _n in prep.playback_controls(ctls, match=prep._is_drc_switch)],
                         [1, 2])

    def test_playback_drc(self):
        t = FakeTarget()
        self.assertTrue(prep.get_playback_drc(t, 0))
        self.assertEqual(prep.set_playback_drc(t, 0, False, log=lambda s: None), 1)
        self.assertTrue(any("Playback DRC switch off" in c for c in t.cmds))
        self.assertFalse(any("Capture DRC switch" in c for c in t.cmds))
        t = FakeTarget(fail=[r"^amixer .*Playback DRC switch"])
        with self.assertRaises(prep.TargetError):
            prep.set_playback_drc(t, 0, True, log=lambda s: None)
        # A failed read is an unknown state, not a missing switch
        t = FakeTarget(fail=[r"^amixer .* cget .*Playback DRC switch"])
        with self.assertRaises(prep.TargetError):
            prep.get_playback_drc(t, 0)


if __name__ == "__main__":
    unittest.main()
