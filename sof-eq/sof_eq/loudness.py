# SPDX-License-Identifier: BSD-3-Clause
"""Loudness change of an EQ as heard through the speaker.

The programme level change of the EQ, the RMS change of the IEC 60268-1
simulated programme signal, is nearly the same for every EQ: the EQ is
scaled so that the crest factor limited programme signal does not clip,
and any filtering, already the fixed high-pass, raises its crest factor to
about 12 dB. It is the electrical level change and tells the headroom, not what
is heard. A small speaker does not play the bass that an EQ boosts, so
the heard loudness change is that of the EQ and the speaker response
together: the programme spectrum through the measured speaker response,
K-weighted as in ITU-R BS.1770, with and without the EQ.
"""

from __future__ import annotations

from typing import Sequence

import numpy as np
from scipy import signal

from .program_noise import BAND_DB, BAND_HZ

# ITU-R BS.1770 K-weighting at 48 kHz: the head shelving filter and the
# RLB high-pass
_K_STAGES = (
    ([1.53512485958697, -2.69169618940638, 1.19839281085285],
     [1.0, -1.69065929318241, 0.73248077421585]),
    ([1.0, -2.0, 1.0], [1.0, -1.99004745483398, 0.99007225036621]),
)
_K_FS = 48000.0
N_POINTS = 2000


def k_weight_db(f: Sequence[float]) -> np.ndarray:
    """K-weighting magnitude in dB at the frequencies ``f`` in Hz."""
    f = np.asarray(f, dtype=float)
    h = np.ones(f.shape, dtype=complex)
    for b, a in _K_STAGES:
        _w, hs = signal.freqz(b, a, worN=f, fs=_K_FS)
        h = h * hs
    return 20 * np.log10(np.abs(h))


def programme_db(f: Sequence[float]) -> np.ndarray:
    """Power density in dB of the IEC 60268-1 programme signal at ``f``,
    the 1/3 octave band levels divided by frequency as in program_noise."""
    f = np.asarray(f, dtype=float)
    return np.interp(np.log(f), np.log(BAND_HZ), BAND_DB) - 10 * np.log10(f)


def speaker_loudness_change_db(f_spk: Sequence[float], spk_db: Sequence[float],
                               f_eq: Sequence[float], eq_db: Sequence[float]) -> float:
    """Loudness change in dB of the EQ response ``eq_db`` at ``f_eq`` as
    heard through the speaker response ``spk_db`` at ``f_spk``, both
    magnitudes in dB, over the measured band of the speaker within
    20 Hz - 20 kHz. Only the shape of the speaker response matters."""
    f_spk = np.asarray(f_spk, dtype=float)
    ok = f_spk > 0
    lo = max(20.0, float(np.min(f_spk[ok])))
    hi = min(20000.0, float(np.max(f_spk[ok])))
    f = np.geomspace(lo, hi, N_POINTS)
    s = np.interp(np.log(f), np.log(f_spk[ok]), np.asarray(spk_db, dtype=float)[ok])
    e = np.interp(np.log(f), np.log(np.asarray(f_eq, dtype=float)), np.asarray(eq_db, dtype=float))
    # Power levels in dB: the magnitudes in dB add to the power density
    base = programme_db(f) + k_weight_db(f) + s
    df = np.gradient(f)
    p0 = np.sum(10 ** (base / 10) * df)
    p1 = np.sum(10 ** ((base + e) / 10) * df)
    return float(10 * np.log10(p1 / p0))
