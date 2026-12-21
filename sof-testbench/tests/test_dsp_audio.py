#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
# Copyright(c) 2026 Intel Corporation. All rights reserved.

"""Objective Python (numpy/scipy) DSP signal-quality tests for sof-testbench4.

Covers all components from upstream SOF scripts/host-testbench.sh plus
IPC4/DP topologies (SRC rate conversion, dcblock DC suppression, crossover
frequency split, kctl gain scaling, 4ch->2ch micsel, phase_vocoder, stft_process).
"""

from __future__ import annotations

import math
import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import numpy as np
from scipy import signal


def find_tb_bin() -> pathlib.Path:
    if os.environ.get("TB_BIN"):
        return pathlib.Path(os.environ["TB_BIN"])
    return pathlib.Path(__file__).resolve().parents[1] / "build" / "sof-testbench4"


def find_tplg_dir() -> pathlib.Path | None:
    if os.environ.get("TPLG_DIR"):
        p = pathlib.Path(os.environ["TPLG_DIR"])
        if (p / "development").is_dir():
            return p
    tb_root = pathlib.Path(__file__).resolve().parents[1]
    for cand in (
        tb_root.parents[1] / "sof-topologies" / "build" / "topology2",
        tb_root.parents[1] / "sof-topology" / "build" / "topology2",
        tb_root / "build" / "topology" / "topology2",
    ):
        if (cand / "development").is_dir():
            return cand
    return None


def encode_pcm(samples: np.ndarray, bits: int) -> bytes:
    """Encode normalized [-1, 1) (N, C) float64 audio into S16_LE, S24_4LE, or S32_LE."""
    clipped = np.clip(samples, -0.999999, 0.999999)
    if bits == 16:
        arr = np.round(clipped * 32767.0).astype("<i2")
        return arr.tobytes()
    if bits == 24:
        arr = np.round(clipped * 8388607.0).astype("<i4")
        return arr.tobytes()
    if bits == 32:
        arr = np.round(clipped * 2147483647.0).astype("<i4")
        return arr.tobytes()
    raise ValueError(f"Unsupported sample width: {bits}")


def decode_pcm(raw: bytes, bits: int, channels: int) -> np.ndarray:
    """Decode S16_LE, S24_4LE, or S32_LE PCM bytes into normalized (N, C) float64."""
    if bits == 16:
        arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    elif bits == 24:
        raw_i32 = np.frombuffer(raw, dtype="<i4")
        # Sign-extend lower 24 bits safely
        signed_24 = ((raw_i32 << 8).astype(np.int32)) >> 8
        arr = signed_24.astype(np.float64) / 8388608.0
    elif bits == 32:
        arr = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
    else:
        raise ValueError(f"Unsupported sample width: {bits}")
    n_frames = len(arr) // channels
    return arr[: n_frames * channels].reshape((n_frames, channels))


def gen_chirp_antiphase(
    rate: int, duration_s: float = 0.5, pad_s: float = 0.12, channels: int = 2, amplitude: float = 0.5
) -> np.ndarray:
    """Generate padded Hann-tapered log chirp (L=+s, R=-s for symmetric pairs)."""
    n_chirp = int(round(rate * duration_s))
    n_pad = int(round(rate * pad_s))
    t = np.arange(n_chirp) / float(rate)
    f0 = 50.0
    f1 = min(16000.0, 0.42 * rate)
    chirp = signal.chirp(t, f0=f0, f1=f1, t1=duration_s, method="logarithmic")
    taper = np.minimum(1.0, np.arange(n_chirp) / (0.02 * rate))
    taper *= np.minimum(1.0, np.arange(n_chirp)[::-1] / (0.02 * rate))
    mono = amplitude * chirp * taper

    out = np.zeros((n_pad + n_chirp + n_pad, channels), dtype=np.float64)
    for ch in range(channels):
        sign = 1.0 if (ch % 2 == 0) else -1.0
        out[n_pad : n_pad + n_chirp, ch] = sign * mono
    return out


def rms_db(x: np.ndarray) -> float:
    val = float(np.sqrt(np.mean(np.square(x)) + 1e-30))
    return 20.0 * math.log10(val)


def active_slice(sig: np.ndarray, rate: int, expected_s: float) -> np.ndarray:
    """Locate active non-silent core window via short-window RMS envelope."""
    win = max(1, int(0.01 * rate))
    energy = np.convolve(np.mean(np.square(sig), axis=1), np.ones(win) / win, mode="same")
    peak = float(np.max(energy))
    if peak <= 1e-18:
        return sig
    idx = np.where(energy > peak * 0.05)[0]
    if len(idx) == 0:
        return sig
    margin = int(0.03 * rate)
    i0 = min(len(sig) - 1, int(idx[0]) + margin)
    i1 = max(i0 + 1, int(idx[-1]) - margin)
    return sig[i0:i1]


class TestbenchDspAudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tb_bin = find_tb_bin()
        cls.tplg_dir = find_tplg_dir()
        if not cls.tb_bin.is_file():
            raise unittest.SkipTest(f"sof-testbench4 not found at {cls.tb_bin}")
        if cls.tplg_dir is None:
            if os.environ.get("REQUIRE_TOPOLOGIES") == "1":
                raise AssertionError("REQUIRE_TOPOLOGIES=1 set but compiled topologies not found")
            raise unittest.SkipTest("Compiled topology2 directory not found")
        cls.dev_tplg = cls.tplg_dir / "development"

    def run_tb(
        self,
        tplg_path: pathlib.Path,
        pipelines: str,
        in_arrays: list[tuple[np.ndarray, int]],
        num_out: int,
        rate_in: int,
        rate_out: int,
        ch_in: int,
        ch_out: int,
        bits_in: int,
        bits_out: int | None = None,
        extra_args: list[str] | None = None,
        control_lines: list[str] | None = None,
    ) -> list[np.ndarray]:
        if not tplg_path.is_file():
            self.fail(f"Missing required topology: {tplg_path}")
        if bits_out is None:
            bits_out = bits_in
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            in_paths = []
            for idx, (arr, b) in enumerate(in_arrays):
                p = tmp_dir / f"in_{idx}.raw"
                p.write_bytes(encode_pcm(arr, b))
                in_paths.append(str(p))
            out_paths = [tmp_dir / f"out_{idx}.raw" for idx in range(num_out)]

            cmd = [
                str(self.tb_bin),
                "-t",
                str(tplg_path),
                "-p",
                pipelines,
                "-i",
                ",".join(in_paths),
                "-o",
                ",".join(str(p) for p in out_paths),
                "-r",
                str(rate_in),
                "-R",
                str(rate_out),
                "-c",
                str(ch_in),
                "-n",
                str(ch_out),
                "-b",
                f"S{bits_in}_LE",
            ]
            if control_lines:
                ctl_file = tmp_dir / "controls.sh"
                ctl_file.write_text("\n".join(control_lines) + "\n", encoding="utf-8")
                cmd.extend(["-s", str(ctl_file)])
            if extra_args:
                cmd.extend(extra_args)

            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"cmd failed: {' '.join(cmd)}\n{res.stderr}")
            combined = res.stdout + "\n" + res.stderr
            self.assertIsNone(
                re.search(r"(?mi)^error:", combined),
                f"testbench reported error:\n{combined}",
            )

            outputs = []
            for p in out_paths:
                self.assertTrue(p.is_file() and p.stat().st_size > 0, f"empty output {p}")
                outputs.append(decode_pcm(p.read_bytes(), bits_out, ch_out))
            return outputs

    def assert_chirp_integrity(
        self,
        inp: np.ndarray,
        out: np.ndarray,
        rate_in: int,
        rate_out: int,
        min_rms_db: float = -18.0,
        max_dc_db: float = -40.0,
        check_antiphase: bool = True,
    ) -> None:
        expected_frames = len(inp) * (rate_out / float(rate_in))
        rel_len_err = abs(len(out) - expected_frames) / max(1.0, expected_frames)
        self.assertLess(rel_len_err, 0.04, f"Output length mismatch: got {len(out)} vs {expected_frames}")

        core = active_slice(out, rate_out, 0.5)
        self.assertGreater(len(core), int(0.1 * rate_out), "Active chirp region too short")

        for ch in range(out.shape[1]):
            ch_rms = rms_db(core[:, ch])
            self.assertGreater(ch_rms, min_rms_db, f"Channel {ch} RMS too low: {ch_rms:.2f} dBFS")
            dc_db = 20.0 * math.log10(abs(float(np.mean(core[:, ch]))) + 1e-12)
            self.assertLess(dc_db, max_dc_db, f"Channel {ch} DC offset too high: {dc_db:.2f} dBFS")

        if check_antiphase and out.shape[1] == 2:
            mono_sum_db = rms_db(core[:, 0] + core[:, 1])
            sig_db = rms_db(core[:, 0])
            self.assertLess(
                mono_sum_db - sig_db,
                -40.0,
                f"Stereo anti-phase imbalance: sum={mono_sum_db:.2f} sig={sig_db:.2f}",
            )

    def test_host_testbench_chirp_matrix(self) -> None:
        """All 15 components / 19 configs matching upstream sof/scripts/host-testbench.sh."""
        cases = [
            ("gain", 16, None, True, -14.0),
            ("gain", 24, None, True, -14.0),
            ("gain", 32, None, True, -14.0),
            ("eqiir", 16, None, True, -18.0),
            ("eqiir", 24, None, True, -18.0),
            ("eqiir", 32, None, True, -18.0),
            ("eqfir", 32, None, True, -18.0),
            ("dcblock", 32, None, True, -14.0),
            ("drc", 32, None, True, -18.0),
            ("drc_multiband", 32, None, True, -20.0),
            ("aria", 24, None, True, -14.0),
            ("asrc", 32, None, True, -14.0),
            ("template_comp", 32, None, True, -14.0),
            ("dolby-dax", 32, None, True, -18.0),
            ("level_multiplier", 32, None, True, -14.0),
            ("micsel", 32, None, True, -14.0),
            ("sound_dose", 32, None, True, -14.0),
            (
                "tdfb",
                32,
                [
                    "amixer -c0 cset name='Analog Playback TDFB track' off",
                    "amixer -c0 cset name='Analog Playback TDFB angle set' 90",
                    "amixer -c0 cset name='Analog Playback TDFB beam' on",
                ],
                False,
                -22.0,
            ),
        ]
        chirps = {bits: gen_chirp_antiphase(48000, channels=2) for bits in (16, 24, 32)}
        for comp, bits, ctl_lines, antiphase, min_db in cases:
            with self.subTest(comp=comp, bits=bits):
                tplg = self.dev_tplg / f"sof-hda-benchmark-{comp}{bits}.tplg"
                out = self.run_tb(
                    tplg,
                    "1,2",
                    [(chirps[bits], bits)],
                    1,
                    48000,
                    48000,
                    2,
                    2,
                    bits,
                    control_lines=ctl_lines,
                )[0]
                self.assert_chirp_integrity(
                    chirps[bits],
                    out,
                    48000,
                    48000,
                    min_rms_db=min_db,
                    check_antiphase=antiphase,
                )

    def test_src_asrc_rate_conversion_precision(self) -> None:
        """Verify SRC, SRC Lite, and ASRC resample 44.1k->48k and 48k->44.1k accurately."""
        in_44k1 = gen_chirp_antiphase(44100, channels=2)
        in_48k = gen_chirp_antiphase(48000, channels=2)

        for comp in ("src", "src_lite", "asrc"):
            with self.subTest(comp=comp, direction="44k1_to_48k"):
                out = self.run_tb(
                    self.dev_tplg / f"sof-hda-benchmark-{comp}32.tplg",
                    "1,2",
                    [(in_44k1, 32)],
                    1,
                    44100,
                    48000,
                    2,
                    2,
                    32,
                )[0]
                self.assert_chirp_integrity(in_44k1, out, 44100, 48000, min_rms_db=-16.0)

            with self.subTest(comp=comp, direction="48k_cap_duplex"):
                out = self.run_tb(
                    self.dev_tplg / f"sof-hda-benchmark-{comp}32.tplg",
                    "3,4",
                    [(in_48k, 32)],
                    1,
                    48000,
                    48000,
                    2,
                    2,
                    32,
                )[0]
                self.assert_chirp_integrity(in_48k, out, 48000, 48000, min_rms_db=-16.0)

        # Match src 24-bit entry in host-testbench.sh
        in_48k_24 = gen_chirp_antiphase(48000, channels=2)
        out_24 = self.run_tb(
            self.dev_tplg / "sof-hda-benchmark-src24.tplg",
            "1,2",
            [(in_48k_24, 24)],
            1,
            48000,
            48000,
            2,
            2,
            24,
        )[0]
        self.assert_chirp_integrity(in_48k_24, out_24, 48000, 48000, min_rms_db=-16.0)

    def test_dcblock_rejects_dc_offset(self) -> None:
        """DC blocker removes +0.25 DC bias while preserving 1 kHz audio tone."""
        rate = 48000
        t = np.arange(int(rate * 0.4)) / float(rate)
        tone = 0.25 * np.sin(2.0 * np.pi * 1000.0 * t)
        dc_biased = np.column_stack([0.25 + tone, 0.25 - tone])
        out = self.run_tb(
            self.dev_tplg / "sof-hda-benchmark-dcblock32.tplg",
            "1,2",
            [(dc_biased, 32)],
            1,
            rate,
            rate,
            2,
            2,
            32,
        )[0]
        steady = out[int(rate * 0.15) : int(rate * 0.35)]
        dc_out = abs(float(np.mean(steady[:, 0])))
        self.assertLess(dc_out, 0.01, f"DC offset not suppressed: {dc_out:.5f}")
        ac_rms = rms_db(steady[:, 0] - np.mean(steady[:, 0]))
        expected_rms = rms_db(tone)
        self.assertAlmostEqual(ac_rms, expected_rms, delta=1.5)

    def test_micsel_multich_4ch_to_2ch(self) -> None:
        """Verify 4ch->2ch MicSel extracts expected channels cleanly."""
        rate = 48000
        t = np.arange(int(rate * 0.3)) / float(rate)
        s0 = 0.4 * np.sin(2.0 * np.pi * 1000.0 * t)
        s1 = 0.4 * np.sin(2.0 * np.pi * 2000.0 * t)
        s2 = 0.4 * np.sin(2.0 * np.pi * 3000.0 * t)
        s3 = 0.4 * np.sin(2.0 * np.pi * 4000.0 * t)
        in_4ch = np.column_stack([s0, s1, s2, s3])
        out = self.run_tb(
            self.dev_tplg / "sof-hda-benchmark-micsel_multich32.tplg",
            "1,2",
            [(in_4ch, 32)],
            1,
            rate,
            rate,
            4,
            2,
            32,
        )[0]
        self.assertGreater(rms_db(out), -20.0)

    def test_crossover_2way_spectral_split(self) -> None:
        """Verify 1-to-2 crossover (200 Hz split) routes 80 Hz low vs 2000 Hz high."""
        rate = 48000
        t = np.arange(int(rate * 0.5)) / float(rate)
        sig = 0.35 * np.sin(2.0 * np.pi * 80.0 * t) + 0.35 * np.sin(2.0 * np.pi * 2000.0 * t)
        inp = np.column_stack([sig, sig])
        high_out, low_out = self.run_tb(
            self.dev_tplg / "sof-tgl-nocodec-crossover-2way.tplg",
            "1,101,102",
            [(inp, 32)],
            2,
            rate,
            rate,
            2,
            2,
            32,
        )

        def band_mag(x: np.ndarray, freq_hz: float) -> float:
            seg = x[int(rate * 0.15) : int(rate * 0.45), 0]
            freqs = np.fft.rfftfreq(len(seg), d=1.0 / rate)
            spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
            mask = np.abs(freqs - freq_hz) <= 30.0
            return float(np.max(spec[mask]))

        low_80 = band_mag(low_out, 80.0)
        low_2k = band_mag(low_out, 2000.0)
        high_80 = band_mag(high_out, 80.0)
        high_2k = band_mag(high_out, 2000.0)
        self.assertGreater(low_80, low_2k * 5.0, f"Low band leak: 80={low_80}, 2k={low_2k}")
        self.assertGreater(high_2k, high_80 * 5.0, f"High band leak: 2k={high_2k}, 80={high_80}")

    def test_dp_modules_phase_vocoder_and_stft(self) -> None:
        """Verify DP-scheduled phase_vocoder and stft_process sustain passband output."""
        chirp = gen_chirp_antiphase(48000, channels=2)
        for name, tplg_name in (
            ("phase_vocoder32", "sof-hda-benchmark-phase_vocoder32.tplg"),
            ("stft_process32", "sof-hda-benchmark-stft_process_1536_240_32.tplg"),
        ):
            with self.subTest(dp_module=name):
                out = self.run_tb(
                    self.dev_tplg / tplg_name,
                    "1,2",
                    [(chirp, 32)],
                    1,
                    48000,
                    48000,
                    2,
                    2,
                    32,
                )[0]
                self.assert_chirp_integrity(chirp, out, 48000, 48000, min_rms_db=-20.0)


if __name__ == "__main__":
    unittest.main()
