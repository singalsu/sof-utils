# SPDX-License-Identifier: BSD-3-Clause
"""Tests of the speaker distortion sweep and the volume handling."""

import contextlib
import io
import math
import os
import subprocess
import sys
import tempfile
import unittest

import numpy as np
from scipy import signal

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from sof_eq import thd, volume  # noqa: E402
from sof_eq.cli import main  # noqa: E402
from sof_eq.target import Target  # noqa: E402

FS = thd.FS


def tone(f, a=0.5, h=(), n=9600, fs=FS):
    t = np.arange(n) / fs
    x = a * np.sin(2 * np.pi * f * t)
    for k, r in h:
        x += a * r * np.sin(2 * np.pi * k * f * t + 0.3)
    return x


class TestSweepParameters(unittest.TestCase):
    def test_band_freqs(self):
        third = thd.band_freqs(100, 10000, 3)
        self.assertEqual(len(third), 21)
        self.assertEqual(third[:4], [100, 125, 160, 200])
        self.assertIn(3150, third)
        self.assertEqual(thd.band_freqs(100, 10000, 1), [125, 250, 500, 1000, 2000, 4000, 8000])

    def test_parse_levels(self):
        self.assertEqual(thd.parse_levels("-30:0:3")[0], -30)
        self.assertEqual(len(thd.parse_levels("-30:0:3")), 11)
        self.assertEqual(thd.parse_levels("-6,-20,-12"), [-20, -12, -6])
        for bad in ("-30:0", "-30:0:0", "0:-30:3", "-6,3", ""):
            with self.assertRaises(ValueError, msg=bad):
                thd.parse_levels(bad)

    def test_level_signal_layout(self):
        freqs = [100.0, 1000.0]
        x = thd.level_signal(freqs, -6.0)
        lay = thd.Layout(FS, freqs)
        self.assertEqual(x.size, lay.length)
        s = lay.tone_window(1)
        self.assertAlmostEqual(np.max(np.abs(x[s:s + lay.n_win])), 10 ** (-6 / 20), places=3)
        # Silence in the noise window and between the bursts
        s = lay.noise_window()
        self.assertFalse(np.any(x[s:s + lay.n_win]))
        self.assertFalse(np.any(x[lay.tone_start(1) - lay.n_gap:lay.tone_start(1)]))


class TestAnalysis(unittest.TestCase):
    def test_harmonic_distortion(self):
        a = thd.analyze_tone(tone(1000, h=((2, 0.01),)), 1000)
        self.assertAlmostEqual(a.thd * 100, 1.0, places=3)
        self.assertAlmostEqual(a.thdn * 100, 1.0, places=2)
        self.assertAlmostEqual(a.harmonics_db[0], -40.0, places=2)
        self.assertAlmostEqual(a.fund_db, 20 * math.log10(0.5 / math.sqrt(2)), places=2)

    def test_clock_drift(self):
        # The capture clock 0.3 % off, the tone is between the FFT bins
        a = thd.analyze_tone(tone(1003.0, h=((3, 0.03),)), 1000)
        self.assertAlmostEqual(a.thd * 100, 3.0, delta=0.05)
        self.assertAlmostEqual(a.thdn * 100, 3.0, delta=0.05)

    def test_harmonic_noise_removed(self):
        rng = np.random.default_rng(4)
        noise = 0.003 * rng.standard_normal(9600)
        x = tone(1000, a=0.05, h=((2, 0.02),)) + 0.003 * rng.standard_normal(9600)
        plain = thd.analyze_tone(x, 1000)
        corr = thd.analyze_tone(x, 1000, noise=noise)
        self.assertGreater(plain.thd, corr.thd + 0.002)
        self.assertAlmostEqual(corr.thd, 0.02, delta=0.003)
        self.assertGreater(corr.thd_floor, 0.01)

    def test_noise_level(self):
        rng = np.random.default_rng(1)
        x = 0.01 * rng.standard_normal(9600)
        # White noise in 20 Hz - 20 kHz of the 24 kHz band
        expect = 20 * math.log10(0.01) + 10 * math.log10(19980 / 24000)
        self.assertAlmostEqual(thd.noise_level_db(x), expect, delta=0.5)

    def test_classify(self):
        a = thd.ToneAnalysis(1000, -20.0, 0.05, 0.05, peak_db=-10)
        self.assertEqual(thd.classify(a, -80, 3, "thdn"), thd.FAIL)
        self.assertEqual(thd.classify(a, -80, 10, "thdn"), thd.PASS)
        # 5 % THD+N that is all noise is not a failure
        quiet = thd.ToneAnalysis(1000, -20.0, 0.05, 0.005, peak_db=-10)
        self.assertEqual(thd.classify(quiet, -20 + 20 * math.log10(0.05), 3, "thdn"), thd.NOISY)
        # A weak tone whose harmonics are far over their noise fails
        weak = thd.ToneAnalysis(100, -52.0, 0.17, 0.14, peak_db=-45, thd_floor=0.01)
        self.assertEqual(thd.classify(weak, -60, 3, "thdn"), thd.FAIL)
        self.assertEqual(thd.classify(weak, -50, 3, "thdn"), thd.FAIL)
        weak.thd_floor = 0.05
        self.assertEqual(thd.classify(weak, -60, 3, "thdn"), thd.FAIL)
        weak.thd_floor = 0.08
        self.assertEqual(thd.classify(weak, -60, 3, "thdn"), thd.NO_TONE)
        weak.thd_floor = 0.05
        weak.fund_db = -40.0
        # 14 % THD over a 5 % noise floor is a failure, over 8 % it is not
        self.assertEqual(thd.classify(weak, -60, 3, "thdn"), thd.FAIL)
        weak.thd_floor = 0.08
        self.assertEqual(thd.classify(weak, -60, 3, "thdn"), thd.NOISY)
        # The noise share is removed from the THD+N
        n_db = -20 + 20 * math.log10(0.04)
        self.assertEqual(thd.classify(thd.ToneAnalysis(1000, -20.0, 0.045, 0.01, peak_db=-10),
                                      n_db, 3, "thdn"), thd.NOISY)
        self.assertEqual(thd.classify(thd.ToneAnalysis(1000, -20.0, 0.045, 0.02, peak_db=-10),
                                      -90, 3, "thd"), thd.PASS)
        self.assertEqual(thd.classify(thd.ToneAnalysis(1000, -20.0, 0.01, 0.01, peak_db=-0.5),
                                      -90, 3, "thdn"), thd.CLIP)
        self.assertEqual(thd.classify(thd.ToneAnalysis(1000, -85.0, 0.01, 0.01, peak_db=-70),
                                      -90, 3, "thdn"), thd.NO_TONE)

    def test_marker_before_a_loud_burst(self):
        # A loud burst in the chirp band, e.g. at a peak of the speaker
        # response, correlates more than the quiet marker before it
        freqs = [2000.0, 3150.0]
        x = thd.level_signal(freqs, -6.0)
        lay = thd.Layout(FS, freqs)
        s0 = lay.tone_start(0)
        x[s0:s0 + lay.n_tone] *= 4.0
        x[:lay.n_mark] *= 0.3
        rng = np.random.default_rng(4)
        y = np.concatenate([np.zeros(FS // 2), x, np.zeros(FS)])
        y = y + 1e-4 * rng.standard_normal(y.size)
        d, ch = thd.find_marker(y[:, None])
        self.assertEqual(ch, 0)
        self.assertLess(abs(d - FS // 2), 48)     # not the burst a second later

    def test_failed_capture_is_played_again_or_stops_the_sweep(self):
        cfg = thd.ThdConfig("", "", freqs=[1000.0, 2000.0], simulate=True,
                            levels_db=[-24.0, -18.0, -12.0], confirm=False)

        def run(bad):
            calls = []

            def capture(x):
                calls.append(1)
                if len(calls) in bad:
                    return np.zeros((x.size + FS, 1))    # no marker
                return thd.simulate_capture(x)
            log = []
            res = thd.measure_thd(Target(), cfg, log=log.append, capture=capture)
            return res, calls, log

        # Once: the level is played again
        res, calls, log = run({2})
        self.assertEqual(len(calls), 4)
        self.assertTrue(any("playing -18.0 dBFS again" in s for s in log))
        self.assertEqual(sorted({p.level_db for p in res.points}), [-24.0, -18.0, -12.0])
        # Twice: the sweep stops and keeps the measured levels
        res, calls, log = run({2, 3})
        self.assertEqual(len(calls), 3)
        self.assertEqual({p.level_db for p in res.points}, {-24.0})
        self.assertTrue(any("capture of -18.0 dBFS failed twice" in w for w in res.warnings))
        # At the first level there is nothing to keep
        with self.assertRaises(thd.ThdError):
            run({1, 2})

    def test_marker_not_found(self):
        rng = np.random.default_rng(2)
        with self.assertRaises(thd.ThdError):
            thd.find_marker(0.01 * rng.standard_normal((FS * 3, 1)))


def pt(f, level, status, value):
    return thd.ThdPoint(f, level, status, value, value)


class TestLimits(unittest.TestCase):
    def test_limits(self):
        points = [
            pt(100, -12, thd.PASS, 0.01), pt(100, -9, thd.FAIL, 0.06),
            pt(200, -12, thd.FAIL, 0.1),
            pt(400, -12, thd.PASS, 0.01), pt(400, -9, thd.PASS, 0.02),
            pt(800, -12, thd.NOISY, 0.05), pt(800, -9, thd.PASS, 0.01),
            pt(800, -6, thd.CLIP, 0.01),
            pt(1600, -12, thd.NO_TONE, math.nan),
        ]
        lims = {lim.freq: lim for lim in thd.compute_limits(points, [100, 200, 400, 800, 1600],
                                                            3.0, "thdn")}
        # 1 % -> 6 % crosses 3 % at log(3)/log(6) of the 3 dB step
        self.assertAlmostEqual(lims[100].level_db, -12 + 3 * math.log(3) / math.log(6), places=3)
        self.assertEqual(lims[100].reason, "threshold")
        self.assertIsNone(lims[200].level_db)
        self.assertEqual(lims[200].reason, "below range")
        self.assertEqual((lims[400].level_db, lims[400].reason), (-9, "not reached"))
        self.assertEqual((lims[800].level_db, lims[800].reason), (-9, "clip"))
        self.assertEqual(lims[1600].reason, "no clean tone")


class TestSweep(unittest.TestCase):
    def test_simulated_sweep(self):
        played = []

        def capture(x):
            played.append(x)
            return thd.simulate_capture(x)

        cfg = thd.ThdConfig("", "", freqs=[100.0, 1000.0, 3150.0], simulate=True,
                            confirm=False)
        res = thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)
        lims = {lim.freq: lim for lim in res.limits()}
        self.assertEqual(lims[100].reason, "threshold")
        self.assertLess(lims[100].level_db, -18)
        self.assertEqual(lims[1000].reason, "not reached")
        self.assertEqual(lims[3150].reason, "threshold")
        self.assertAlmostEqual(res.noise_db, -78, delta=2)
        # A stopped frequency is not played at the higher levels
        last_100 = max(p.level_db for p in res.points if p.freq == 100)
        self.assertEqual(lims[100].first_fail_db, last_100)
        n_bursts = [round((x.size - thd.Layout(FS, []).length) / (FS * (thd.TONE_T_S
                                                                        + thd.GAP_T_S)))
                    for x in played]
        self.assertEqual(n_bursts[0], 3)
        self.assertEqual(n_bursts[-1], 1)
        self.assertEqual(len(played), len(cfg.levels_db))

    def test_noise_transient_is_repeated(self):
        calls = []
        rng = np.random.default_rng(5)

        def capture(x):
            calls.append(x.size)
            y = thd.simulate_capture(x)
            if len(calls) == 2:      # a room noise during the bursts of the 2nd level
                s = FS // 2 + thd.Layout(FS, [1000.0]).tone_start(0)
                y[s:] += 0.01 * rng.standard_normal(y[s:].shape)
            return y

        cfg = thd.ThdConfig("", "", freqs=[1000.0, 2000.0], levels_db=[-24.0, -21.0, -18.0],
                            simulate=True)
        res = thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)
        self.assertEqual(len(calls), 4)          # 3 levels and one repeat
        self.assertTrue(all(lim.reason == "not reached" for lim in res.limits()))
        self.assertEqual(len([w for w in res.warnings if "noise transient" in w]), 2)
        cfg.confirm = False
        calls.clear()
        res = thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(lim.reason == "threshold" for lim in res.limits()))

    def test_weak_repeat_over_the_threshold_keeps_the_failure(self):
        calls = []
        rng = np.random.default_rng(6)

        def capture(x):
            calls.append(x.size)
            y = thd.simulate_capture(x)
            s = FS // 2 + thd.Layout(FS, [1000.0]).tone_start(0)
            if len(calls) == 2:      # fails at the 2nd level
                y[s:] += 0.01 * rng.standard_normal(y[s:].shape)
            elif len(calls) == 3:    # the repeat is a weak, noisy tone
                y[s:] *= 3e-3
                y[s:] += 1e-4 * rng.standard_normal(y[s:].shape)
            return y

        cfg = thd.ThdConfig("", "", freqs=[1000.0], levels_db=[-24.0, -21.0, -18.0],
                            simulate=True)
        res = thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)
        self.assertEqual(len(calls), 3)          # stopped after the repeat
        self.assertEqual(res.point(1000.0, -21.0).status, thd.FAIL)
        self.assertFalse(any("noise transient" in w for w in res.warnings))

    def test_amplifier_mute_stops_the_sweep(self):
        calls = []

        def capture(x):
            calls.append(1)
            y = thd.simulate_capture(x)
            if len(calls) >= 3:      # the amplifier protection mutes the output
                pad = FS // 2 + thd.Layout(FS, []).n_mark + FS // 10
                y[pad:] *= 1e-3
            return y

        cfg = thd.ThdConfig("", "", freqs=[1000.0, 2000.0], simulate=True,
                            levels_db=[-24.0, -21.0, -18.0, -15.0])
        res = thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)
        self.assertEqual(len(calls), 3)                    # the 4th level is not played
        self.assertTrue(any("output dropped at -18.0 dBFS" in w for w in res.warnings))
        lims = res.limits()
        self.assertEqual([(lim.level_db, lim.reason) for lim in lims],
                         [(-21.0, "not reached"), (-21.0, "not reached")])

    def test_amplifier_limiter_is_reported(self):
        def capture(x):
            y = thd.simulate_capture(x)
            level = 20 * np.log10(np.max(np.abs(x[FS // 2:])))
            if level > -20:          # a limiter holds the output at -20 dBFS
                y *= 10 ** ((-20 - level) / 20)
            return y

        cfg = thd.ThdConfig("", "", freqs=[1000.0, 2000.0], simulate=True,
                            levels_db=[-24.0, -21.0, -18.0, -15.0])
        res = thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)
        warn = [w for w in res.warnings if "amplifier limiter" in w]
        self.assertEqual(len(warn), 1)
        self.assertIn("from -21.0 to -18.0 dBFS", warn[0])

    @staticmethod
    def _rattle(x, growth):
        """``x`` with a 2nd harmonic of its 500 Hz part, 6 % at -30 dBFS,
        growing ``growth`` dB per dB of level."""
        b, a = signal.butter(2, [400.0, 630.0], btype="band", fs=FS)
        xb = signal.lfilter(b, a, x)
        amp = np.max(np.abs(x[FS // 2:]))
        ref = 10 ** (-30 / 20)
        return x + 0.12 * xb ** 2 / ref * (amp / ref) ** (growth - 1)

    def test_buzz_is_measured_further(self):
        cfg = thd.ThdConfig("", "", freqs=[500.0, 1000.0], simulate=True,
                            levels_db=[-30.0, -27.0, -24.0, -21.0, -18.0])
        log = []
        res = thd.measure_thd(Target(), cfg, log=log.append,
                              capture=lambda x: thd.simulate_capture(self._rattle(x, 0.0)))
        st = [res.point(500.0, lv).status for lv in cfg.levels_db]
        self.assertEqual(st[:3], [thd.BUZZ] * 3)
        self.assertEqual(st[3:], [thd.PASS] * 2)           # under the raised threshold
        warn = [w for w in res.warnings if "rattle or buzz" in w]
        self.assertEqual(len(warn), 1)
        self.assertTrue(warn[0].startswith("500 Hz:"))
        lim = res.limits()[0]
        self.assertEqual((lim.level_db, lim.reason), (-18.0, "not reached, buzz"))
        self.assertGreater(thd.buzz_threshold([p for p in res.points if p.freq == 500.0],
                                              cfg.threshold_pct, cfg.metric), 9.0)
        # The CSV keeps the buzz and its threshold
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.csv")
            thd.write_csv(path, res)
            again = thd.read_csv(path)
        self.assertEqual(again.limits()[0].reason, "not reached, buzz")

    def test_growing_distortion_is_stopped_after_probes(self):
        cfg = thd.ThdConfig("", "", freqs=[500.0, 1000.0], simulate=True,
                            levels_db=[-30.0, -27.0, -24.0, -21.0, -18.0])
        res = thd.measure_thd(Target(), cfg, log=lambda s: None,
                              capture=lambda x: thd.simulate_capture(self._rattle(x, 2.0)))
        self.assertEqual([p.level_db for p in res.points if p.freq == 500.0],
                         [-30.0, -27.0, -24.0])
        self.assertFalse(any(p.status == thd.BUZZ for p in res.points))
        lim = res.limits()[0]
        self.assertEqual((lim.level_db, lim.reason), (None, "below range"))

    def test_no_tone_raises(self):
        cfg = thd.ThdConfig("", "", freqs=[1000.0], levels_db=[-6.0])
        rng = np.random.default_rng(3)

        def capture(x):
            # Only the marker gets through
            y = np.zeros(x.size + FS)
            y[FS // 2:FS // 2 + x.size] = x
            y[FS // 2 + thd.Layout(FS, []).n_mark:] = 0
            return (y + 1e-4 * rng.standard_normal(y.size))[:, None]

        with self.assertRaises(thd.ThdError):
            thd.measure_thd(Target(), cfg, log=lambda s: None, capture=capture)

    def test_csv_round_trip(self):
        cfg = thd.ThdConfig("", "", freqs=[125.0, 4000.0], levels_db=[-20.0, -10.0, 0.0],
                            simulate=True)
        res = thd.measure_thd(Target(), cfg, log=lambda s: None)
        res.warnings.append("example warning")
        res.volume = "sw"
        with tempfile.TemporaryDirectory() as d:
            paths = thd.save_result(res, d, "x")
            back = thd.read_csv(paths[0])
            with open(paths[1]) as fh:
                self.assertIn("freq_hz,limit_dbfs", fh.read())
            res.volume = ""
            self.assertEqual(thd.read_csv(thd.save_result(res, d, "z")[0]).volume, "")
        self.assertEqual(back.volume, "sw")
        self.assertEqual(back.freqs, res.freqs)
        self.assertEqual(back.levels_db, res.levels_db)
        self.assertEqual(back.warnings, ["example warning"])
        self.assertAlmostEqual(back.noise_db, res.noise_db, places=0)
        self.assertEqual([p.status for p in back.points], [p.status for p in res.points])
        for a, b in zip(back.points, res.points):
            self.assertAlmostEqual(a.thdn, b.thdn, places=5)
        self.assertEqual([(lim.freq, lim.reason) for lim in back.limits()],
                         [(lim.freq, lim.reason) for lim in res.limits()])


CGET_SOF = """numid=46,iface=MIXER,name='Pre Mixer Speaker Playback Volume'
  ; type=INTEGER,access=rw---R--,values=2,min=0,max=45,step=0
  : values=32,32
  | dBscale-min=-90.00dB,step=2.00dB,mute=1
"""


class FakeTarget(Target):
    """amixer of a card with SOF gains and an amplifier volume."""

    def __init__(self):
        super().__init__()
        self.values = {"Pre Mixer Speaker Playback Volume": [32, 32],
                       "Post Mixer Speaker Playback Volume": [45, 45],
                       "Post Mixer Jack Out Playback Volume": [10, 10],
                       "rt1320-1 FU21 Playback Volume": [80, 80]}
        self.sets = []

    def run(self, cmd, check=True, input_bytes=None, timeout=None):
        if cmd[3] == "controls":
            out = "".join(f"numid={i},iface=MIXER,name='{n}'\n"
                          for i, n in enumerate(self.values, 1))
            out += "numid=99,iface=MIXER,name='Speaker Switch'\n"
        elif cmd[3] == "cget":
            name = cmd[4].split("name=", 1)[1]
            vmax = 87 if name.startswith("rt1320") else 45
            v = self.values[name]
            out = (f"numid=1,iface=MIXER,name='{name}'\n"
                   f"  ; type=INTEGER,access=rw---R--,values=2,min=0,max={vmax},step=0\n"
                   f"  : values={v[0]},{v[1]}\n")
        else:   # amixer -q -c N cset iface=MIXER,name=... values
            name = cmd[5].split("name=", 1)[1]
            self.values[name] = [int(v) for v in cmd[6].split(",")]
            self.sets.append((name, cmd[6]))
            out = ""
        return subprocess.CompletedProcess(cmd, 0, out.encode(), b"")


class TestVolume(unittest.TestCase):
    def test_sof_gain_controls(self):
        sdw = ["Pre Mixer Speaker Playback Volume", "Post Mixer Speaker Playback Volume",
               "Pre Mixer Jack Out Playback Volume", "Pre Mixer Deepbuffer Speaker Volume",
               "rt1320-1 FU21 Playback Volume"]
        self.assertEqual(volume.sof_gain_controls(sdw), sdw[:2])
        hda = ["Pre Mixer Analog Playback Volume", "Post Mixer Analog Playback Volume",
               "Pre Mixer HDMI1 Playback Volume", "Master Playback Volume"]
        self.assertEqual(volume.sof_gain_controls(hda), hda[:2])
        self.assertEqual(volume.sof_gain_controls(hda, "headphone"), hda[:2])

    def test_parse_cget(self):
        info = volume.parse_cget("x", CGET_SOF)
        self.assertEqual((info.values, info.vmin, info.vmax), ([32, 32], 0, 45))
        self.assertAlmostEqual(info.db(32), -26.0)
        self.assertAlmostEqual(info.db(45), 0.0)
        self.assertFalse(info.at_max)
        self.assertIn("-26.0 dB", info.describe())
        self.assertIsNone(volume.parse_cget("x", "; type=BOOLEAN\n: values=on"))

    def test_max_volume_restores(self):
        tgt = FakeTarget()
        log = []
        with self.assertRaises(KeyboardInterrupt):
            with volume.MaxVolume(tgt, 0, log=log.append):
                self.assertEqual(tgt.values["Pre Mixer Speaker Playback Volume"], [45, 45])
                raise KeyboardInterrupt
        self.assertEqual(tgt.values["Pre Mixer Speaker Playback Volume"], [32, 32])
        # Already at the maximum, not written; other endpoints untouched
        self.assertEqual([n for n, _v in tgt.sets], ["Pre Mixer Speaker Playback Volume"] * 2)
        self.assertEqual(tgt.values["Post Mixer Jack Out Playback Volume"], [10, 10])
        self.assertTrue(any("rt1320-1 FU21 Playback Volume is 80/87" in s for s in log))


class TestCli(unittest.TestCase):
    def test_thd_simulate(self):
        with tempfile.TemporaryDirectory() as d, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = main(["thd", "--simulate", "--dir", d, "--freqs", "125,1000",
                       "--levels", "-20,-10,0"])
            self.assertEqual(rc, 0)
            names = sorted(os.listdir(d))
        self.assertEqual(names, ["thd-simulated-distortion.png", "thd-simulated-limit.png",
                                 "thd-simulated-limits.csv", "thd-simulated-map.png",
                                 "thd-simulated.csv"])
        self.assertIn("Distortion limits", out.getvalue())

    def test_heatmap(self):
        from sof_eq import plot
        points = [thd.ThdPoint(125.0, -20.0, thd.NOISY, 0.2, 0.05),
                  thd.ThdPoint(125.0, -10.0, thd.FAIL, 0.1, 0.1),
                  thd.ThdPoint(1000.0, -20.0, thd.PASS, 0.01, 0.01),
                  thd.ThdPoint(1000.0, -10.0, thd.PASS, 0.02, 0.02)]
        res = thd.ThdResult([125.0, 1000.0], [-20.0, -10.0, 0.0], 3.0, "thdn", points)
        spec = plot.thd_heatmap_spec(res)
        self.assertEqual(spec.z.shape, (3, 2))
        self.assertTrue(np.isnan(spec.z[2, 0]))           # not played
        self.assertAlmostEqual(spec.z[0, 1], -40.0)
        self.assertEqual(sorted(m.label for m in spec.markers), ["noisy", "stopped"])
        self.assertEqual(spec.line.y[0], -20.0)            # noisy, then stopped at -10
        self.assertEqual(plot._edges([100.0, 1000.0], True)[1], math.sqrt(100 * 1000))
        with tempfile.TemporaryDirectory() as d:
            for dark in (False, True):
                png = os.path.join(d, f"map{dark}.png")
                plot.save_png(spec, png, dark=dark)
                self.assertGreater(os.path.getsize(png), 1000)

    def test_thd_bad_arguments(self):
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["thd", "--simulate", "--freqs", "15000"]), 2)
            self.assertEqual(main(["thd", "--simulate", "--threshold", "0"]), 2)
            self.assertEqual(main(["thd", "--simulate", "--play-channel", "3"]), 2)
            self.assertEqual(main(["thd", "--simulate", "--levels", "-6,3"]), 1)

    def test_thd_dry_run(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["thd", "--simulate", "--dry-run", "--octave"]), 0)
        self.assertIn("Frequencies  : 7, 125 - 8000 Hz", out.getvalue())


if __name__ == "__main__":
    unittest.main()
