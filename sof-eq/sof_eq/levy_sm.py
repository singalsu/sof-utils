# SPDX-License-Identifier: BSD-3-Clause
"""IIR EQ fit with the Levy and Steiglitz-McBride methods.

Port of the SOF Octave tool sof_eq_levy_sm_fit.m. The magnitude target is
made minimum phase with the real cepstrum, optionally on a frequency
warped axis, then fitted by the weighted equation error method of Levy
and refined by Steiglitz-McBride iterations that re-weight the equation
error with 1/|A|^2 of the previous iteration. Unstable poles are reflected
inside the unit circle. The warped filter is mapped back by substituting
the allpass for the unit delay.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

import numpy as np
from scipy import interpolate, signal

from .parametric import PEQ_HP2, PEQ_LP2, define_parametric_eq


@dataclass
class LevySmOptions:
    """Options of :func:`levy_sm_fit`, defaults as in sof_ucm2_eq_generate.m."""

    n_bq: int = 3                 # number of biquads to fit, order 2 * n_bq
    highpass: float = 80.0        # fixed HP2 frequency in Hz
    lowpass: float = 10000.0      # LP2 frequency of the EQ target in Hz, not in the IIR,
                                  # the highest one for adapt_lowpass()
    fixed: Optional[List[List[float]]] = None  # fixed rows, default the HP2 at highpass
    fmin: float = 150.0           # fit band in Hz, weight 1
    fmax: float = 8000.0
    f_lo: float = 100.0           # soft band edges, weight w_edge, 0 beyond
    f_hi: float = 12000.0
    hold_hi: bool = True          # the target is held from f_hi up to fs / 2 with the
                                  # weight 1, the EQ keeps its gain without a shelf or a
                                  # low-pass, weight 0 in the SOF Octave tool
    w_edge: float = 0.3
    noct: float = 1 / 2           # fractional octave smoothing of the target, 1/3
                                  # in the SOF Octave tool fits narrow high Q details
    max_boost: float = 8.0        # dB over the 500 Hz - 5 kHz median, fixed rows excluded,
                                  # 12 in the SOF Octave tool, a larger boost costs loudness
    dip_db: float = 3.0           # dB above the 1 octave smoothed target
    lambda_: float = 0.75         # frequency warping, about Bark at 48 kHz
    iter: int = 10                # Steiglitz-McBride iterations
    f_correct_lo: Optional[float] = None  # no correction below, Hz
    f_correct_hi: Optional[float] = None  # no correction above, Hz
    nfft: int = 4096              # uniform frequency grid size

    def fixed_rows(self) -> List[List[float]]:
        """Return the fixed parametric EQ rows that are not fitted."""
        if self.fixed is not None:
            return [list(r) for r in self.fixed]
        return [[PEQ_HP2, self.highpass, 0, 0]]


@dataclass
class LevySmInfo:
    """Smoothed and limited target, its upper limit and the fixed rows
    response, all on the input frequency grid. The limits apply to the
    target without the fixed rows, d_s and d_max include them."""

    d_s: np.ndarray
    d_max: np.ndarray
    h_fixed: np.ndarray


def smooth_noct(f, x, noct: float, valid) -> np.ndarray:
    """Mean of ``x`` over +/- noct / 2 octaves around each valid point."""
    lf = np.log2(np.asarray(f, dtype=float))
    x = np.asarray(x, dtype=float)
    valid = np.asarray(valid, dtype=bool)
    xv = np.where(valid, x, 0.0)
    cs = np.concatenate([[0.0], np.cumsum(xv)])
    cn = np.concatenate([[0], np.cumsum(valid.astype(int))])
    # f is ascending, the window is [lf - noct/2, lf + noct/2]
    lo = np.searchsorted(lf, lf - noct / 2 - 1e-12, side="left")
    hi = np.searchsorted(lf, lf + noct / 2 + 1e-12, side="right")
    y = np.zeros_like(x)
    cnt = cn[hi] - cn[lo]
    ok = valid & (cnt > 0)
    y[ok] = (cs[hi] - cs[lo])[ok] / cnt[ok]
    return y


def _row_db(row, f, fs):
    z, p, k = define_parametric_eq([row], fs)
    zz = np.exp(1j * 2 * np.pi * np.asarray(f) / fs)
    num = k * np.ones(zz.shape, dtype=complex)
    for zi in z:
        num *= zz - zi
    den = np.ones(zz.shape, dtype=complex)
    for pi_ in p:
        den *= zz - pi_
    return 20 * np.log10(np.abs(num / den) + 1e-12)


# The target low-pass is lowered from LevySmOptions.lowpass in 1/12 octave
# steps, not under LOWPASS_MIN_HZ, until the smoothed correction from
# LOWPASS_CHECK_HZ up to the IIR fit band edge f_hi is at most the max boost
# over the mid band level
LOWPASS_MIN_HZ = 3000.0
LOWPASS_CHECK_HZ = 5000.0
LOWPASS_STEP_OCT = 1 / 12


def _correction(f, d_db, fs, opt: "LevySmOptions", valid):
    """The correction by the fitted biquads, without the fixed rows and
    held outside the correction range, as fitted by :func:`levy_sm_fit`."""
    h_fixed = np.zeros(f.shape)
    for row in opt.fixed_rows():
        h_fixed += _row_db(row, f, fs)
    d_c = d_db - h_fixed
    # No correction outside the range: the correction continues at its
    # level at the range edges, the fixed rows still apply there
    lo, hi = opt.f_correct_lo, opt.f_correct_hi
    for edge, hold in ((lo, f < (lo or 0)), (hi, f > (hi or np.inf))):
        if edge is not None:
            d_c[valid & hold] = np.interp(np.log(edge), np.log(f[valid]), d_c[valid])
    return d_c, h_fixed


def adapt_lowpass(f: Sequence[float], d_db: Sequence[float], fs: float,
                  opt: "LevySmOptions") -> float:
    """Return the target low-pass frequency for the correction ``d_db``
    (target minus measurement) that was computed with the target low-pass
    ``opt.lowpass``.

    A small speaker falls faster in the treble than the target low-pass,
    the correction then asks for a large treble boost on the least certain
    part of the measurement. The low-pass is lowered from ``opt.lowpass``
    until the correction, smoothed as for the fit, from 5 kHz to the IIR
    fit band edge is at most ``opt.max_boost`` over the mid band level, the
    same limit as for the bass, but not under 3 kHz.
    """
    f = np.asarray(f, dtype=float).ravel()
    d_db = np.asarray(d_db, dtype=float).ravel()
    valid = np.isfinite(d_db)
    d_c, _h = _correction(f, d_db, fs, opt, valid)
    f_top = min(opt.f_hi, opt.f_correct_hi or np.inf)
    band = valid & (f >= LOWPASS_CHECK_HZ) & (f <= f_top)
    jm = valid & (f >= 500) & (f <= 5000)
    if not np.any(band) or not np.any(jm):
        return float(opt.lowpass)
    lp0 = _row_db([PEQ_LP2, opt.lowpass, 0, 0], f, fs)
    fc = float(opt.lowpass)
    while True:
        d_lp = _row_db([PEQ_LP2, fc, 0, 0], f, fs) - lp0
        d_s = smooth_noct(f, d_c + d_lp, opt.noct, valid)
        ref = np.median(d_s[jm])
        if np.max(d_s[band]) - ref <= opt.max_boost or fc <= LOWPASS_MIN_HZ:
            return fc
        fc = float(round(max(fc * 2 ** -LOWPASS_STEP_OCT, LOWPASS_MIN_HZ)))


def _minphase(m_db: np.ndarray) -> np.ndarray:
    n = m_db.size
    lm = np.log(10 ** (m_db / 20))
    full = np.concatenate([lm, lm[-2:0:-1]])
    c = np.real(np.fft.ifft(full))
    nn = full.size
    fold = np.zeros(nn)
    fold[0] = c[0]
    fold[1:nn // 2] = 2 * c[1:nn // 2]
    fold[nn // 2] = c[nn // 2]
    return np.exp(np.fft.fft(fold))[:n]


def _levy_fit(h, w, nb: int, na: int, wt):
    zk = np.exp(-1j * w)
    m = np.hstack([zk[:, None] ** np.arange(nb + 1),
                   -h[:, None] * zk[:, None] ** np.arange(1, na + 1)])
    sw = np.sqrt(wt)
    m = m * sw[:, None]
    r = h * sw
    x, *_ = np.linalg.lstsq(np.vstack([m.real, m.imag]), np.concatenate([r.real, r.imag]),
                            rcond=None)
    return x[:nb + 1], np.concatenate([[1.0], x[nb + 1:]])


def _polystab(a):
    r = np.roots(a)
    k = np.abs(r) > 1
    r[k] = 1 / np.conj(r[k])
    # np.poly() of no roots is a scalar, keep a polynomial for n_bq = 0
    return a[0] * np.atleast_1d(np.real(np.poly(r)))


def _dewarp(c, lam: float):
    n = c.size - 1
    q = np.zeros(n + 1)
    for kk in range(n + 1):
        t = np.array([1.0])
        for _ in range(kk):
            t = np.convolve(t, [-lam, 1])
        for _ in range(n - kk):
            t = np.convolve(t, [1, -lam])
        q = q + c[kk] * t
    return q


def levy_sm_fit(f: Sequence[float], d_db: Sequence[float], fs: float,
                opt: LevySmOptions = None):
    """Fit an IIR EQ to the desired response ``d_db`` (target minus
    measurement) on the log spaced frequency grid ``f``.

    Returns (z, p, k, info) with the zeros, poles and gain of the fitted
    filter without the fixed rows, overall level free. With
    ``opt.f_correct_lo`` and ``opt.f_correct_hi`` the correction by the
    fitted biquads is held at its level at those frequencies below and
    above them, so the EQ does not correct the lower and higher
    frequencies.
    """
    if opt is None:
        opt = LevySmOptions()
    if opt.n_bq < 0:
        raise ValueError(f"The number of fitted biquads must not be negative: {opt.n_bq}")
    f = np.asarray(f, dtype=float).ravel()
    d_db = np.asarray(d_db, dtype=float).ravel()
    valid = np.isfinite(d_db)
    lo, hi = opt.f_correct_lo, opt.f_correct_hi
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError(f"Correction range {lo:g} - {hi:g} Hz is empty")
    # The smoothing and the boost limits apply to the correction by the
    # fitted biquads, without the fixed rows. Otherwise a limited boost
    # makes the fit boost against the fixed high-pass and cancel it.
    d_c, h_fixed = _correction(f, d_db, fs, opt, valid)
    d_s = smooth_noct(f, d_c, opt.noct, valid)
    jm = valid & (f >= 500) & (f <= 5000)
    ref = np.median(d_s[jm])
    d_max = (ref + opt.max_boost) * np.ones(f.shape)
    d_s[valid] = np.minimum(d_s[valid], d_max[valid])
    if np.isfinite(opt.dip_db):
        d_1 = smooth_noct(f, d_s, 1, valid)
        d_max[valid] = np.minimum(d_max[valid], d_1[valid] + opt.dip_db)
        d_s[valid] = np.minimum(d_s[valid], d_max[valid])
    d_fit = d_s

    # Uniform grid in the warped frequency domain, nu in 0..pi
    n = opt.nfft
    nu = np.linspace(0, np.pi, n)
    lam = opt.lambda_
    w = nu - 2 * np.arctan(lam * np.sin(nu) / (1 + lam * np.cos(nu)))
    fw = w * fs / (2 * np.pi)
    lf = np.log(f[valid])
    # The target is held beyond the soft band edges, or beyond the fit band
    # if that is wider, it has full weight up to its edges
    fq = np.minimum(np.maximum(fw, min(opt.f_lo, opt.fmin)), max(opt.f_hi, opt.fmax))
    ip = interpolate.interp1d(lf, d_fit[valid], kind="linear", fill_value="extrapolate",
                              assume_sorted=True)
    m_db = ip(np.log(np.maximum(fq, f[valid][0])))
    wt = np.zeros(n)
    wt[(fw >= opt.f_lo) & (fw <= opt.f_hi)] = opt.w_edge
    wt[(fw >= opt.fmin) & (fw <= opt.fmax)] = 1
    if opt.hold_hi:
        wt[fw > max(opt.f_hi, opt.fmax)] = 1
    if lam == 0:
        wt = wt / np.maximum(fw, opt.f_lo)
        wt = wt / np.max(wt)

    h = _minphase(m_db)
    nb = 2 * opt.n_bq
    b, a = _levy_fit(h, nu, nb, nb, wt)
    a = _polystab(a)
    for _ in range(opt.iter):
        ea = np.abs(np.polyval(a[::-1], np.exp(-1j * nu)))
        b, a = _levy_fit(h, nu, nb, nb, wt / np.maximum(ea, 1e-6) ** 2)
        a = _polystab(a)
    if lam != 0:
        b = _dewarp(b, lam)
        a = _dewarp(a, lam)
        b = b / a[0]
        a = a / a[0]
    z, p, k = signal.tf2zpk(b, a)
    return z, p, float(k), LevySmInfo(d_s + h_fixed, d_max + h_fixed, h_fixed)
