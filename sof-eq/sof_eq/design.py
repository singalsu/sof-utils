# SPDX-License-Identifier: BSD-3-Clause
"""Equalizer design from a measured frequency response.

Port of the SOF Octave tools sof_eq_defaults.m, sof_eq_compute.m,
sof_eq_compute_tot_response.m, sof_eq_align.m and sof_eq_norm.m. The
:class:`EqDesign` fields have the same names and meaning as the Octave
``eq`` struct fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence

import numpy as np
from scipy import interpolate, signal

from .parametric import db, define_parametric_eq, fir_response, zpk_response
from .program_noise import program_noise
from .quant import oround


@dataclass
class EqDesign:
    """Equalizer design parameters and results, see sof_eq_defaults.m."""

    fs: float = 48000.0
    f_align: float = 997.0
    db_align: float = 0.0
    logsmooth_plot: float = 1 / 3
    logsmooth_eq: float = 1 / 3
    np_fine: int = 5000
    # FIR constraints
    fmin_fir: float = 200.0
    fmax_fir: float = 15e3
    amax_fir: float = 20.0
    amin_fir: float = -20.0
    fir_beta: float = 8.0
    fir_length: int = 63
    fir_minph: int = 0            # 0 linear, 1 minimum, 2 automatic phase
    fir_minph_tol_db: float = 0.5
    fir_minph_used: Optional[int] = None
    fir_autoband: bool = True
    enable_fir: bool = False
    # IIR
    iir_biquads_max: int = 8
    enable_iir: bool = False
    peq: List[List[float]] = field(default_factory=list)
    iir_extra_zpk: Optional[tuple] = None
    # Settings of the design for the product configuration comments: the
    # LevySmOptions of the IIR fit and the measurement file names
    fit_opt: Optional[Any] = None
    meas_files: List[str] = field(default_factory=list)
    # The inputs of the design as given, for the design data file: the
    # averaged Measurement, the LevySmOptions and the FirOptions
    inputs: Optional[tuple] = None
    err_max_db: Optional[np.ndarray] = None
    # Measurement and target
    raw_f: np.ndarray = field(default_factory=lambda: np.array([10.0, 100e3]))
    raw_m_db: np.ndarray = field(default_factory=lambda: np.array([0.0, 0.0]))
    target_f: np.ndarray = field(default_factory=lambda: np.array([10.0, 100e3]))
    target_m_db: np.ndarray = field(default_factory=lambda: np.array([0.0, 0.0]))
    parametric_target_response: List[List[float]] = field(default_factory=list)
    fir_compensate_iir: bool = True
    # Normalization, loudness / peak / 1k / program_noise
    iir_norm_type: str = "loudness"
    iir_norm_offs_db: float = 0.0
    fir_norm_type: str = "loudness"
    fir_norm_offs_db: float = 0.0
    norm_program_noise_margin_db: float = 1.0
    norm_program_noise_crest: float = 2.0
    norm_program_noise_s: float = 60.0
    # Biquads scaling in the blob quantization, 'sine' or 'program_noise'
    iir_scaling: str = "sine"
    iir_scaling_margin_db: float = 1.0
    # Computed
    f: Optional[np.ndarray] = None
    m_db: Optional[np.ndarray] = None
    m_db_s: Optional[np.ndarray] = None
    t_db: Optional[np.ndarray] = None
    err_db: Optional[np.ndarray] = None
    err_db_s: Optional[np.ndarray] = None
    logsmooth_noct: int = 0
    p_z: Optional[np.ndarray] = None
    p_p: Optional[np.ndarray] = None
    p_k: float = 1.0
    iir_eq_db: Optional[np.ndarray] = None
    err2_db: Optional[np.ndarray] = None
    t_fir_db: Optional[np.ndarray] = None
    b_fir: Optional[np.ndarray] = None
    fir_eq_db: Optional[np.ndarray] = None
    tot_eq_db: Optional[np.ndarray] = None
    m_eqd: Optional[np.ndarray] = None
    m_eqd_s: Optional[np.ndarray] = None
    m_eq_loss: float = 0.0
    fir_deviation: Optional[tuple] = None
    # Smoothed and limited desired EQ response of the IIR fit
    fit_target_db: Optional[np.ndarray] = None

    def copy(self) -> "EqDesign":
        """Return a shallow copy with copied arrays."""
        kw = {}
        for k, v in self.__dict__.items():
            kw[k] = v.copy() if isinstance(v, np.ndarray) else v
        return EqDesign(**kw)


def _first_index_gt(f, x) -> int:
    idx = np.nonzero(f > x)[0]
    return int(idx[0])


def align(f, m, f_align: float, m_align: float):
    """Offset ``m`` to cross ``m_align`` dB at ``f_align`` Hz.

    Returns (aligned, offset, index) like sof_eq_align.m.
    """
    p = int(np.nonzero(f < f_align)[0][-1]) + 1
    offs = m_align - m[p]
    return m + offs, offs, p


def logsmooth(f, m_db, c: float):
    """1/c octave moving average smoothing on the log frequency grid.

    Returns (smoothed, points per octave) like logsmooth() in
    sof_eq_compute.m.
    """
    ind1 = np.nonzero(f < 1000)[0]
    ind2 = np.nonzero(f < 2000)[0]
    noct = int(ind2[-1] - ind1[-1])
    n = int(2 * oround(c * noct / 2))
    tmp = signal.lfilter(np.ones(n) / n, 1, m_db)
    # A -inf dB point at fs / 2 gives NaN at the end, as in Octave
    with np.errstate(invalid="ignore"):
        tail = np.linspace(tmp[-1], m_db[-1], n // 2)
    ms = np.concatenate([tmp[n // 2:], tail])
    ms[:n] = ms[n - 1]
    return ms, noct


def _fix_response_dcnyquist(f, m, fs):
    f = np.asarray(f, dtype=float).ravel()
    m = np.asarray(m, dtype=float).ravel()
    if f.size != m.size:
        raise ValueError("There must be equal number of points in frequency and magnitude data")
    if f.size == 0:
        raise ValueError("Frequencies vector is empty")
    if np.min(f) > 0:
        f = np.concatenate([[0.0], f])
        m = np.concatenate([[m[0]], m])
    if np.max(f) < fs / 2:
        f = np.concatenate([f, [fs / 2]])
        m = np.concatenate([m, [m[-1]]])
    return f, m


def _map_to_logfreq(f0, m0, f1, f2, n):
    f = np.logspace(np.log10(f1), np.log10(f2), n)
    m = np.interp(f, f0, m0)
    m[-1] = m[-2]
    return f, m


def parametric_target_db(eq: EqDesign) -> np.ndarray:
    """The response of the parametric target of ``eq`` in dB on its log
    frequency grid, see :func:`preprocess_responses`."""
    tz, tp, tk = define_parametric_eq(eq.parametric_target_response, eq.fs)
    return db(zpk_response(tz, tp, tk, eq.f, eq.fs))


def preprocess_responses(eq: EqDesign) -> None:
    """Extend the measurement to 0..fs/2, map it to a dense log frequency
    grid and smooth it for plotting."""
    f0, m0 = _fix_response_dcnyquist(eq.raw_f, eq.raw_m_db, eq.fs)
    eq.f, eq.m_db = _map_to_logfreq(f0, m0, 1, eq.fs / 2, eq.np_fine)
    eq.m_db_s, _ = logsmooth(eq.f, eq.m_db, eq.logsmooth_plot)
    eq.t_db = None
    if eq.target_m_db is not None and len(eq.target_m_db) > 0:
        f0, m0 = _fix_response_dcnyquist(eq.target_f, eq.target_m_db, eq.fs)
        _, eq.t_db = _map_to_logfreq(f0, m0, 1, eq.fs / 2, eq.np_fine)


def _spline_corner(m, p, nn):
    x = np.array([p - nn, p - nn + 1, p + nn - 1, p + nn])
    cs = interpolate.CubicSpline(x, m[x], bc_type="not-a-knot")
    xx = np.arange(p - nn, p + nn + 1)
    m[xx] = cs(xx)


def get_fir_target(f, err2_db, fmin_fir, fmax_fir, amin_fir, amax_fir, noct, auto):
    """FIR target from the residual error after the IIR, limited to the
    FIR band and gain range. Returns (target, fmin_fir, fmax_fir)."""
    m = err2_db - err2_db[_first_index_gt(f, 1e3) - 1]
    if auto:
        g = np.nonzero((f < 6e3) & (f > 1e3))[0]
        j0 = int(np.nonzero(m[g] == np.max(m[g]))[0][0])
        ipeak = j0 + g[0] + 1
        lo = np.nonzero(f < 1e3)[0]
        hit = np.nonzero(m[lo] > m[ipeak])[0]
        if hit.size:
            fmin_fir = f[hit[-1]]
        hi = np.nonzero(f > 6e3)[0]
        hit = np.nonzero(m[hi] > m[ipeak])[0]
        if hit.size:
            fmax_fir = f[hit[0] + hi[0] + 1]
    nn = int(oround(noct / 8))
    ind1 = np.nonzero(f < fmin_fir)[0]
    ind2 = np.nonzero(f > fmax_fir)[0]
    p1 = int(ind1[-1]) + 1
    p2 = int(ind2[0]) - 1 if ind2.size else f.size - 1
    # The smoothed residual is not finite near fs / 2 where the target
    # low-pass is -inf dB, keep the band edge and its spline points under it
    last = int(np.nonzero(np.isfinite(m))[0][-1])
    if p2 + nn > last:
        p2 = last - nn
        fmax_fir = float(f[p2])
        ind2 = np.arange(p2 + 1, f.size)
    m = m.copy()
    m[ind1] = m[p1]
    m[ind2] = m[p2]
    m = np.clip(m, amin_fir, amax_fir)
    if p2 + nn < m.size - 1:
        _spline_corner(m, p2, nn)
    if p1 - nn >= 0:
        _spline_corner(m, p1, nn)
    return m, fmin_fir, fmax_fir


def compute_linph_fir(f_hz, m_db, taps: int, fs: float, beta: float = 4.0) -> np.ndarray:
    """Linear phase FIR with the magnitude ``m_db`` by frequency sampling
    and a Kaiser window."""
    if taps % 2 == 0:
        print("Warning: Even FIR length requested.")
    n_fft = int(2 * 2 ** np.ceil(np.log2(taps)))
    n_half = n_fft // 2 + 1
    f_fft = np.linspace(0, fs / 2, n_half)
    m_lin = 10 ** (np.asarray(m_db) / 20)
    f_hz = np.asarray(f_hz, dtype=float)
    if f_hz[0] > 0:
        f_hz = np.concatenate([[0.0], f_hz])
        m_lin = np.concatenate([[m_lin[0]], m_lin])
    a_half = np.interp(f_fft, f_hz, m_lin)
    a = np.concatenate([a_half, np.conj(a_half[-2:0:-1])])
    h = np.real(np.fft.fftshift(np.fft.ifft(a)))
    half = (taps - 1) // 2
    b0 = h[n_half - 1 - half:n_half + half]
    b = b0 * signal.windows.kaiser(b0.size, beta)
    if b.size < taps:
        b = np.concatenate([b, [0.0]])
    return b


def _mypoly(roots: np.ndarray) -> np.ndarray:
    # Sort roots to increasing angle for more consistent behavior, then
    # build the polynomial from 16 partial products to limit the error.
    r = roots[np.argsort(np.abs(np.angle(roots)), kind="stable")]
    n = r.size
    n1 = 16
    if n < 2 * n1 + 1:
        return np.real(np.poly(r))
    rpb = n // n1
    rem = n % n1
    i1 = [0] * n1
    i2 = [0] * n1
    i1[0] = 1
    for i in range(n1 - 1):
        if rem > 0:
            i2[i] = i1[i] + rpb
            rem -= 1
        else:
            i2[i] = i1[i] + rpb - 1
        i1[i + 1] = i2[i] + 1
    i2[n1 - 1] = n
    t1 = [np.poly(r[i1[i] - 1:i2[i]]) for i in range(n1)]
    t2 = [np.convolve(t1[i], t1[n1 - 1 - i]) for i in range(8)]
    t3 = [np.convolve(t2[i], t2[7 - i]) for i in range(4)]
    t4 = [np.convolve(t3[0], t3[3]), np.convolve(t3[1], t3[2])]
    return np.real(np.convolve(t4[0], t4[1]))


def compute_minph_fir(f, m_db, fir_length: int, fs: float, beta: float) -> np.ndarray:
    """Minimum phase FIR from the roots of a double length linear phase
    FIR designed for the squared magnitude."""
    n = 2 * fir_length + 1
    m_db2 = 20 * np.log10((10 ** (np.asarray(m_db) / 20)) ** 2)
    blin = compute_linph_fir(f, m_db2, n, fs, beta)
    myeps = 1e-3
    zr = np.roots(blin)
    minzeros = zr[np.abs(zr) < 1 - myeps]
    outzeros = zr[np.abs(zr) > 1 - myeps]
    circlezeros = outzeros[np.abs(outzeros) < 1 + myeps]
    if circlezeros.size:
        sc = circlezeros[np.argsort(np.angle(circlezeros), kind="stable")]
        pos = sc[np.angle(sc) > 0]
        neg = sc[np.angle(sc) < 0][::-1]
        half = []
        for zz in (pos, neg):
            for i in range(0, zz.size - 1, 2):
                x = np.mean(np.angle(zz[i:i + 2]))
                half.append(complex(np.cos(x), np.sin(x)))
        if len(half) * 2 < circlezeros.size - 0.1:
            half.append(complex(-1, 0))
        minzeros = np.concatenate([minzeros, np.array(half, dtype=complex)])
    bmin = _mypoly(minzeros)
    _, hmin = signal.freqz(bmin, 1, worN=512, fs=fs)
    return 10 ** (np.max(m_db) / 20) * bmin / np.max(np.abs(hmin))


def fir_deviation(b, f, t_db, fs: float):
    """RMS and max deviation in dB of the FIR response from the target,
    with the mean level difference removed. Inf for an invalid FIR."""
    b = np.asarray(b, dtype=float)
    if b.size == 0 or not np.all(np.isfinite(b)) or not np.any(b):
        return np.inf, np.inf
    h_db = 20 * np.log10(np.abs(fir_response(b, f, fs)) + 1e-12)
    d = h_db - t_db
    d = d - np.mean(d)
    return float(np.sqrt(np.mean(d**2))), float(np.max(np.abs(d)))


def _select_fir(eq: EqDesign, verbose: bool):
    b_min = compute_minph_fir(eq.f, eq.t_fir_db, eq.fir_length, eq.fs, eq.fir_beta)
    b_lin = compute_linph_fir(eq.f, eq.t_fir_db, eq.fir_length, eq.fs, eq.fir_beta)
    band = (eq.f >= eq.fmin_fir) & (eq.f <= eq.fmax_fir)
    rms_min, max_min = fir_deviation(b_min, eq.f[band], eq.t_fir_db[band], eq.fs)
    rms_lin, max_lin = fir_deviation(b_lin, eq.f[band], eq.t_fir_db[band], eq.fs)
    eq.fir_deviation = (rms_min, max_min, rms_lin, max_lin)
    if verbose:
        print(f"FIR deviation from target in [{eq.fmin_fir:.0f}, {eq.fmax_fir:.0f}] Hz: "
              f"minimum phase {rms_min:.2f} dB RMS {max_min:.2f} dB max, "
              f"linear phase {rms_lin:.2f} dB RMS {max_lin:.2f} dB max")
    if not np.isfinite(rms_lin) and not np.isfinite(rms_min):
        raise RuntimeError("Both minimum and linear phase FIR designs failed")
    if np.isfinite(rms_min) and not rms_min > rms_lin + eq.fir_minph_tol_db:
        if verbose:
            print("Using the minimum phase FIR.")
        return b_min, 1
    if verbose:
        print("Warning: Using the linear phase FIR, the minimum phase design "
              "deviates more from the target.")
    return b_lin, 0


def compute_tot_response(eq: EqDesign) -> None:
    """Update the IIR, FIR, combined and simulated equalized responses."""
    eq.iir_eq_db = db(zpk_response(eq.p_z, eq.p_p, eq.p_k, eq.f, eq.fs))
    eq.fir_eq_db = db(fir_response(eq.b_fir, eq.f, eq.fs))
    eq.tot_eq_db = eq.iir_eq_db + eq.fir_eq_db
    eq.m_eqd = eq.m_db + eq.tot_eq_db
    eq.m_eqd_s, adjust, p = align(eq.f, eq.m_db_s + eq.tot_eq_db, eq.f_align, eq.db_align)
    eq.m_eqd = eq.m_eqd + adjust
    eq.m_eq_loss = float(eq.tot_eq_db[p])


def _level_norm_fweight(f):
    # Pink noise like weight with 2nd order high-pass and 3rd order
    # low-pass corners, the butter() and freqs() calls of sof_eq_norm.m.
    b_hp, a_hp = signal.butter(2, 22.4, "high", analog=True)
    b_lp, a_lp = signal.butter(3, 22.4e3, analog=True)
    _, h = signal.freqs(np.convolve(b_hp, b_lp), np.convolve(a_hp, a_lp), worN=f)
    m0 = 20 * np.log10(np.abs(h))
    noct = np.log(np.max(f) / np.min(f)) / np.log(2)
    m = m0 - np.linspace(0, 3 * noct, f.size)
    m = m - np.max(m)
    return 10 ** (m / 20)


def _iir_filter(eq: EqDesign, x):
    sos = signal.zpk2sos(eq.p_z, eq.p_p, eq.p_k)
    return signal.sosfilt(sos, x)


def normalize(eq: EqDesign, x_psn: Optional[np.ndarray] = None) -> None:
    """Scale the IIR and FIR gains with the selected normalization types,
    see sof_eq_norm.m."""
    w_lin = _level_norm_fweight(eq.f)
    m_lin_fir = 10 ** (eq.fir_eq_db / 20)
    m_lin_iir = 10 ** (eq.iir_eq_db / 20)
    i1k = _first_index_gt(eq.f, 1e3) - 1
    if "program_noise" in (eq.iir_norm_type.lower(), eq.fir_norm_type.lower()) and x_psn is None:
        x_psn = program_noise(eq.fs, eq.norm_program_noise_s, eq.norm_program_noise_crest, 1)
    target = 10 ** (-eq.norm_program_noise_margin_db / 20)
    t = eq.iir_norm_type.lower()
    if t == "loudness":
        g_iir = 1 / (np.sum(m_lin_iir * w_lin) / np.sum(w_lin))
    elif t == "1k":
        g_iir = 1 / m_lin_iir[i1k]
    elif t == "peak":
        g_iir = 10 ** (-np.max(eq.iir_eq_db) / 20)
    elif t == "program_noise":
        g_iir = target / np.max(np.abs(_iir_filter(eq, x_psn)))
    else:
        raise ValueError("Requested IIR normalization is not supported")
    t = eq.fir_norm_type.lower()
    if t == "loudness":
        g_fir = 1 / (np.sum(m_lin_fir * w_lin) / np.sum(w_lin))
    elif t == "1k":
        g_fir = 1 / m_lin_fir[i1k]
    elif t == "peak":
        g_fir = 10 ** (-np.max(eq.fir_eq_db) / 20)
    elif t == "program_noise":
        # The FIR input is the normalized IIR output so that the margin
        # applies to the EQ output
        x = _iir_filter(eq, x_psn) * g_iir if eq.enable_iir else x_psn
        g_fir = target / np.max(np.abs(signal.lfilter(eq.b_fir, 1, x)))
    else:
        raise ValueError("Requested FIR normalization is not supported")
    if eq.enable_fir:
        eq.b_fir = eq.b_fir * g_fir * 10 ** (eq.fir_norm_offs_db / 20)
    if eq.enable_iir:
        eq.p_k = eq.p_k * g_iir * 10 ** (eq.iir_norm_offs_db / 20)
    compute_tot_response(eq)


def compute(eq: EqDesign, verbose: bool = True, x_psn: Optional[np.ndarray] = None) -> EqDesign:
    """Design the EQ, see sof_eq_compute.m. ``eq`` is updated in place and
    returned."""
    if not eq.enable_iir and not eq.enable_fir:
        print("Warning: Nothing to do. Please enable FIR or IIR!")
    preprocess_responses(eq)
    if len(eq.parametric_target_response) > 0:
        eq.t_db = parametric_target_db(eq)
    if eq.t_db is None:
        print("Warning: No target response is defined.")
    eq.m_db_s, offs, _ = align(eq.f, eq.m_db_s, eq.f_align, eq.db_align)
    eq.raw_m_db = np.asarray(eq.raw_m_db) + offs
    eq.m_db = eq.m_db + offs
    eq.t_db, _, _ = align(eq.f, eq.t_db, eq.f_align, eq.db_align)
    eq.err_db = eq.t_db - eq.m_db
    eq.err_db_s, eq.logsmooth_noct = logsmooth(eq.f, eq.err_db, eq.logsmooth_eq)

    if eq.enable_iir:
        eq.p_z, eq.p_p, eq.p_k = define_parametric_eq(eq.peq, eq.fs)
        if eq.iir_extra_zpk:
            ez, ep, ek = eq.iir_extra_zpk
            eq.p_z = np.concatenate([eq.p_z, np.asarray(ez, dtype=complex).ravel()])
            eq.p_p = np.concatenate([eq.p_p, np.asarray(ep, dtype=complex).ravel()])
            eq.p_k = eq.p_k * ek
        if max(eq.p_z.size, eq.p_p.size) > 2 * eq.iir_biquads_max:
            raise ValueError("Maximum number of IIR biquads is exceeded")
    else:
        eq.p_z = np.array([], dtype=complex)
        eq.p_p = np.array([], dtype=complex)
        eq.p_k = 1.0
    eq.iir_eq_db = db(zpk_response(eq.p_z, eq.p_p, eq.p_k, eq.f, eq.fs))

    err_db_s = eq.err_db_s
    if eq.err_max_db is not None:
        err_db_s = np.minimum(err_db_s, eq.err_max_db)
    eq.err2_db = err_db_s - eq.iir_eq_db if eq.fir_compensate_iir else err_db_s
    if eq.enable_fir:
        eq.t_fir_db, eq.fmin_fir, eq.fmax_fir = get_fir_target(
            eq.f, eq.err2_db, eq.fmin_fir, eq.fmax_fir, eq.amin_fir, eq.amax_fir,
            eq.logsmooth_noct, eq.fir_autoband)
        if eq.fir_minph == 0:
            eq.b_fir = compute_linph_fir(eq.f, eq.t_fir_db, eq.fir_length, eq.fs, eq.fir_beta)
            eq.fir_minph_used = 0
        elif eq.fir_minph == 1:
            eq.b_fir = compute_minph_fir(eq.f, eq.t_fir_db, eq.fir_length, eq.fs, eq.fir_beta)
            eq.fir_minph_used = 1
        elif eq.fir_minph == 2:
            eq.b_fir, eq.fir_minph_used = _select_fir(eq, verbose)
        else:
            raise ValueError(f"Unknown fir_minph {eq.fir_minph}")
    else:
        eq.b_fir = np.array([1.0])
    compute_tot_response(eq)
    normalize(eq, x_psn)
    return eq


def response_band(f: Sequence[float], lo: float, hi: float) -> np.ndarray:
    """Boolean mask of ``lo`` <= f <= ``hi``."""
    f = np.asarray(f)
    return (f >= lo) & (f <= hi)
