# SPDX-License-Identifier: BSD-3-Clause
"""Parametric EQ filter definitions.

Port of the SOF Octave tool sof_eq_define_parametric_eq.m. A parametric EQ
is a list of rows (type, frequency Hz, gain dB, Q).
"""

from __future__ import annotations

import math
from typing import Sequence, Tuple

import numpy as np
from scipy import signal

PEQ_HP1 = 1
PEQ_HP2 = 2
PEQ_LP1 = 3
PEQ_LP2 = 4
PEQ_LS1 = 5
PEQ_LS2 = 6
PEQ_HS1 = 7
PEQ_HS2 = 8
PEQ_PN2 = 9
PEQ_LP4 = 10
PEQ_HP4 = 11
PEQ_LP2G = 12
PEQ_HP2G = 13
PEQ_BP2 = 14
PEQ_NC2 = 15
PEQ_LS2G = 16
PEQ_HS2G = 17

PEQ_NAMES = {
    PEQ_HP1: "HP1", PEQ_HP2: "HP2", PEQ_LP1: "LP1", PEQ_LP2: "LP2",
    PEQ_LS1: "LS1", PEQ_LS2: "LS2", PEQ_HS1: "HS1", PEQ_HS2: "HS2",
    PEQ_PN2: "PN2", PEQ_LP4: "LP4", PEQ_HP4: "HP4", PEQ_LP2G: "LP2G",
    PEQ_HP2G: "HP2G", PEQ_BP2: "BP2", PEQ_NC2: "NC2", PEQ_LS2G: "LS2G",
    PEQ_HS2G: "HS2G",
}

Zpk = Tuple[np.ndarray, np.ndarray, float]


def peq_name(peq_type: int) -> str:
    """Return the short name, e.g. 'HP2', of a parametric EQ type."""
    return PEQ_NAMES.get(int(peq_type), f"PEQ_{int(peq_type)}")


def _wmap(w: float, fs: float) -> float:
    t = 1 / fs
    return 2 / t * math.tan(w * t / 2)


def _bilinear(bs, as_, fs):
    return signal.bilinear(bs, as_, fs)


def _low_shelf_1st(fhz, gdb, fs):
    w = _wmap(2 * math.pi * fhz, fs)
    glin = 10 ** (gdb / 20)
    return _bilinear([1, glin * w], [1, w], fs)


def _low_shelf_2nd(fhz, gdb, fs):
    w = _wmap(2 * math.pi * fhz, fs)
    glin = 10 ** (gdb / 20)
    return _bilinear([1, w * math.sqrt(2 * glin), glin * w**2], [1, w * math.sqrt(2), w**2], fs)


def _high_shelf_1st(fhz, gdb, fs):
    w = _wmap(2 * math.pi * fhz, fs)
    glin = 10 ** (gdb / 20)
    return _bilinear([glin, w], [1, w], fs)


def _high_shelf_2nd(fhz, gdb, fs):
    w = _wmap(2 * math.pi * fhz, fs)
    glin = 10 ** (gdb / 20)
    return _bilinear([glin, w * math.sqrt(2 * glin), w**2], [1, w * math.sqrt(2), w**2], fs)


def _peak_2nd(fhz, gdb, q, fs):
    # Audio EQ Cookbook peaking EQ
    a = 10 ** (gdb / 40)
    if q <= 0:
        return [a * a, 0, 0], [1, 0, 0]
    wc = 2 * math.pi * fhz / fs
    alpha = math.sin(wc) / (2 * q)
    a0 = 1 + alpha / a
    b = [(1 + alpha * a) / a0, -2 * math.cos(wc) / a0, (1 - alpha * a) / a0]
    return b, [1, -2 * math.cos(wc) / a0, (1 - alpha / a) / a0]


def _resonance_coefs(f, resonance, fs, highpass):
    cutoff = max(0.0, min(f / (fs / 2), 1.0))
    if cutoff in (0.0, 1.0):
        if highpass:
            return [1 - cutoff, 0, 0], [1, 0, 0]
        return [cutoff, 0, 0], [1, 0, 0]
    resonance = max(0.0, resonance)
    g = 10.0 ** (0.05 * resonance)
    d = math.sqrt((4 - math.sqrt(16 - 16 / (g * g))) / 2)
    theta = math.pi * cutoff
    sn = 0.5 * d * math.sin(theta)
    beta = 0.5 * (1 - sn) / (1 + sn)
    gamma = (0.5 + beta) * math.cos(theta)
    if highpass:
        alpha = 0.25 * (0.5 + beta + gamma)
        b = [2 * alpha, 2 * -2 * alpha, 2 * alpha]
    else:
        alpha = 0.25 * (0.5 + beta - gamma)
        b = [2 * alpha, 2 * 2 * alpha, 2 * alpha]
    return b, [1.0, 2 * -gamma, 2 * beta]


def _band_pass_2nd(f, q, fs):
    frequency = max(0.0, f / (fs / 2))
    q = max(0.0, q)
    if frequency <= 0 or frequency >= 1:
        return [0, 0, 0], [1, 0, 0]
    if q <= 0:
        return [1, 0, 0], [1, 0, 0]
    w0 = math.pi * frequency
    alpha = math.sin(w0) / (2 * q)
    a0 = 1 + alpha
    return [alpha / a0, 0, -alpha / a0], [1, -2 * math.cos(w0) / a0, (1 - alpha) / a0]


def _notch_2nd(f, q, fs):
    frequency = max(0.0, min(f / (fs / 2), 1.0))
    q = max(0.0, q)
    if frequency <= 0 or frequency >= 1:
        return [1, 0, 0], [1, 0, 0]
    if q <= 0:
        return [0, 0, 0], [1, 0, 0]
    w0 = math.pi * frequency
    alpha = math.sin(w0) / (2 * q)
    k = math.cos(w0)
    a0 = 1 + alpha
    return [1 / a0, -2 * k / a0, 1 / a0], [1, -2 * k / a0, (1 - alpha) / a0]


def _shelf_2nd_google(f, db_gain, fs, low):
    frequency = max(0.0, min(f / (fs / 2), 1.0))
    a = 10.0 ** (db_gain / 40)
    if frequency == 1:
        return ([a * a, 0, 0] if low else [1, 0, 0]), [1, 0, 0]
    if frequency <= 0:
        return ([1, 0, 0] if low else [a * a, 0, 0]), [1, 0, 0]
    w0 = math.pi * frequency
    s = 1  # filter slope (1 is max value)
    alpha = 0.5 * math.sin(w0) * math.sqrt((a + 1 / a) * (1 / s - 1) + 2)
    k = math.cos(w0)
    k2 = 2 * math.sqrt(a) * alpha
    ap1 = a + 1
    am1 = a - 1
    if low:
        b0 = a * (ap1 - am1 * k + k2)
        b1 = 2 * a * (am1 - ap1 * k)
        b2 = a * (ap1 - am1 * k - k2)
        a0 = ap1 + am1 * k + k2
        a1 = -2 * (am1 + ap1 * k)
        a2 = ap1 + am1 * k - k2
    else:
        b0 = a * (ap1 + am1 * k + k2)
        b1 = -2 * a * (am1 + ap1 * k)
        b2 = a * (ap1 + am1 * k - k2)
        a0 = ap1 - am1 * k + k2
        a1 = 2 * (am1 - ap1 * k)
        a2 = ap1 - am1 * k - k2
    return [b0 / a0, b1 / a0, b2 / a0], [1, a1 / a0, a2 / a0]


def _tf2zpk(b, a) -> Zpk:
    b = np.atleast_1d(np.asarray(b, dtype=float))
    a = np.atleast_1d(np.asarray(a, dtype=float))
    if not np.any(b):
        return np.array([], dtype=complex), np.array([], dtype=complex), 0.0
    bt = np.trim_zeros(b, "f")
    at = np.trim_zeros(a, "f")
    k = bt[0] / at[0]
    return np.roots(bt).astype(complex), np.roots(at).astype(complex), float(k)


def define_parametric_eq(peq: Sequence[Sequence[float]], fs: float) -> Zpk:
    """Return the cascaded zeros, poles and gain of parametric EQ rows.

    Each row is (type, frequency Hz, gain dB, Q). Rows at or above fs / 2
    are skipped.
    """
    z = []
    p = []
    k = 1.0
    for row in np.atleast_2d(np.asarray(peq, dtype=float)) if len(peq) else []:
        t, f, g, q = int(row[0]), float(row[1]), float(row[2]), float(row[3])
        if f >= fs / 2:
            continue
        zpk = None
        ba = None
        wn = 2 * f / fs
        if t in (PEQ_HP1, PEQ_HP2, PEQ_HP4):
            order = {PEQ_HP1: 1, PEQ_HP2: 2, PEQ_HP4: 4}[t]
            zpk = signal.butter(order, wn, "high", output="zpk")
        elif t in (PEQ_LP1, PEQ_LP2, PEQ_LP4):
            order = {PEQ_LP1: 1, PEQ_LP2: 2, PEQ_LP4: 4}[t]
            zpk = signal.butter(order, wn, "low", output="zpk")
        elif t == PEQ_LS1:
            ba = _low_shelf_1st(f, g, fs)
        elif t == PEQ_LS2:
            ba = _low_shelf_2nd(f, g, fs)
        elif t == PEQ_HS1:
            ba = _high_shelf_1st(f, g, fs)
        elif t == PEQ_HS2:
            ba = _high_shelf_2nd(f, g, fs)
        elif t == PEQ_PN2:
            ba = _peak_2nd(f, g, q, fs)
        elif t == PEQ_HP2G:
            ba = _resonance_coefs(f, q, fs, highpass=True)
        elif t == PEQ_LP2G:
            ba = _resonance_coefs(f, q, fs, highpass=False)
        elif t == PEQ_BP2:
            ba = _band_pass_2nd(f, q, fs)
        elif t == PEQ_NC2:
            ba = _notch_2nd(f, q, fs)
        elif t == PEQ_LS2G:
            ba = _shelf_2nd_google(f, g, fs, low=True)
        elif t == PEQ_HS2G:
            ba = _shelf_2nd_google(f, g, fs, low=False)
        else:
            raise ValueError(f"Unknown parametric EQ type {t}")
        if ba is not None:
            zpk = _tf2zpk(*ba)
        z0, p0, k0 = zpk
        z.extend(np.atleast_1d(z0))
        p.extend(np.atleast_1d(p0))
        k *= float(k0)
    return np.array(z, dtype=complex), np.array(p, dtype=complex), k


def zpk_response(z, p, k, f, fs: float) -> np.ndarray:
    """Complex frequency response of (z, p, k) at the frequencies ``f`` Hz."""
    _, h = signal.freqz_zpk(np.asarray(z), np.asarray(p), k, worN=np.asarray(f, dtype=float),
                            fs=fs)
    return h


def fir_response(b, f, fs: float) -> np.ndarray:
    """Complex frequency response of the FIR ``b`` at the frequencies ``f`` Hz."""
    _, h = signal.freqz(np.asarray(b, dtype=float), 1, worN=np.asarray(f, dtype=float), fs=fs)
    return h


def db(h) -> np.ndarray:
    """Magnitude in dB of a complex response.

    Magnitudes below -400 dB are taken as zeros of the response, -inf dB,
    as with the exact polynomial evaluation of Octave freqz() at e.g. a
    zero at fs / 2.
    """
    m = np.abs(h)
    m = np.where(m < 1e-20, 0.0, m)
    with np.errstate(divide="ignore"):
        return 20 * np.log10(m)
