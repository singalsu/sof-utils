# SPDX-License-Identifier: BSD-3-Clause
"""IEC 60268-1 simulated programme signal.

Port of the SOF Octave tool sof_iec60268_program_noise.m. The random phase
generator differs from Octave, so the signals are statistically equal but
not sample identical to the Octave tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np

# IEC 60268-1 simulated programme signal, 1/3 octave band levels in dB. The
# values are from the SoundExpert test signal page
# (https://soundexpert.org/test-signals) that lists the IEC 60268-1 values.
BAND_HZ = np.array([20, 25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315,
                    400, 500, 630, 800, 1000, 1250, 1600, 2000, 2500, 3150, 4000,
                    5000, 6300, 8000, 10000, 12500, 16000, 20000])
BAND_DB = np.array([-13.4, -10.2, -7.4, -5.2, -3.5, -2.3, -1.4, -0.9, -0.5, -0.2,
                    -0.1, 0, 0, 0, 0, 0, 0, -0.1, -0.3, -0.6, -1, -1.6, -2.5,
                    -3.7, -5.1, -7, -9.4, -11.9, -14.8, -18.2, -21.6])


@dataclass
class ProgramNoiseInfo:
    """Achieved crest factor and 1/3 octave band levels of the signal."""

    crest: float
    rms_dbfs: float
    band_db: np.ndarray


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x**2)))


def _spec_to_time(xh: np.ndarray, n: int) -> np.ndarray:
    x = np.fft.irfft(xh, n)
    return x / _rms(x)


def program_noise_with_info(fs: float = 48000.0, t: float = 30.0, crest: float = 2.0,
                            seed: int = 1):
    """Return (x, info), the simulated programme signal scaled to a 0 dBFS
    peak and its achieved properties.

    The spectrum is set in the frequency domain from the 1/3 octave band
    levels, interpolated on a log frequency axis and divided by frequency
    to get the power per FFT bin. The phases are random. The crest factor
    (peak / RMS) is reduced to ``crest`` by iterative clipping with
    re-imposing of the magnitude spectrum after each clip. Use crest 0 to
    skip the limiting.
    """
    n = int(round(t * fs))
    n += n % 2
    f = np.arange(n // 2 + 1) * fs / n
    k = (f >= BAND_HZ[0]) & (f <= min(BAND_HZ[-1], fs / 2))
    mag = np.zeros(f.shape)
    a_db = np.interp(np.log(f[k]), np.log(BAND_HZ), BAND_DB)
    mag[k] = np.sqrt(10 ** (a_db / 10) / f[k])
    rng = np.random.default_rng(seed)
    ph = 2 * np.pi * rng.random(f.shape)
    x = _spec_to_time(mag * np.exp(1j * ph), n)
    if crest > 0:
        for _ in range(100):
            lim = crest * _rms(x)
            x = np.clip(x, -lim, lim)
            xf = np.fft.rfft(x)
            x = _spec_to_time(mag * np.exp(1j * np.angle(xf)), n)
            if np.max(np.abs(x)) / _rms(x) <= crest * 1.01:
                break
        lim = crest * _rms(x)
        x = np.clip(x, -lim, lim)
    x = x / np.max(np.abs(x))
    p = np.abs(np.fft.rfft(x)) ** 2
    lev = np.zeros(BAND_HZ.shape)
    for i, fb in enumerate(BAND_HZ):
        j = (f >= fb * 2 ** (-1 / 6)) & (f < fb * 2 ** (1 / 6))
        lev[i] = 10 * np.log10(np.sum(p[j]) + np.finfo(float).eps)
    lev -= lev[BAND_HZ == 500][0]
    info = ProgramNoiseInfo(float(np.max(np.abs(x)) / _rms(x)), 20 * np.log10(_rms(x)), lev)
    return x, info


@lru_cache(maxsize=4)
def _cached(fs: float, t: float, crest: float, seed: int) -> np.ndarray:
    x, _ = program_noise_with_info(fs, t, crest, seed)
    x.setflags(write=False)
    return x


def program_noise(fs: float = 48000.0, t: float = 30.0, crest: float = 2.0,
                  seed: int = 1) -> np.ndarray:
    """Return the simulated programme signal, see
    :func:`program_noise_with_info`. The result is cached and read-only."""
    return _cached(float(fs), float(t), float(crest), int(seed))
